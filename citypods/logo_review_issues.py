"""GitHub sub-issue review flow for city logo proposals.

The logo tool writes proposals locally. This module renders them as a GitHub issue with
uploaded cover previews, creates or updates the open sub-issue for an entity, links it to
the add-city issue when one exists, and reads the checked boxes back to approve a choice.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from citypods.city_logos import LogoStore, LogoSubject

REVIEW_LABEL = "city-logo"
NEEDS_LABEL = "needs:logo-review"
DECISION_START = "<!-- citypods:city-logo-decisions:start -->"
DECISION_END = "<!-- citypods:city-logo-decisions:end -->"
MARKER_RE = re.compile(r"<!-- citypods:city-logo-review (\{.*?\}) -->")
OPTION_LINE_RE = re.compile(
    r"^- \[[xX]\] Option (\d+)\s+[\u2014\u2013-]\s+([A-Za-z0-9_]+)\s*$", re.M
)
DUOTONE_LINE_RE = re.compile(r"^- \[[xX]\] Convert logo to duotone\s*$", re.M)
IMAGE_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

TRIGGER_LABELS = {
    "existing_seal_review": "existing seal review",
    "no_approved_logo": "no approved logo yet",
    "source_changed": "source changed since last approval",
}


class GitHubError(RuntimeError):
    """A GitHub API request failed."""


def _iso(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")


def _raw_url(url: str) -> str:
    return re.sub(r"\s+", "", str(url or "").strip())


def _text(value: object, limit: int = 240) -> str:
    text = re.sub(r"[\r\n\t]+", " ", str(value or "")).strip()
    return text[:limit]


def _choice(option: dict) -> str:
    return f"Option {option.get('id')} \u2014 {option.get('method')}"


def _entity_slug(entity: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (entity or "").lower())
    return slug.strip("-") or "unknown"


def _proposal_stamp(proposal: dict) -> str:
    created = str(proposal.get("created_at") or "")
    return re.sub(r"[^0-9A-Za-z]+", "", created)[:15] or "pending"


def proposal_digest(proposal: dict) -> str:
    """Stable content hash so an unchanged monthly proposal skips B2 uploads."""
    fields = (
        "method",
        "source_url",
        "source_page_url",
        "source_sha256",
        "sha256",
        "dhash",
        "color_signature",
        "width",
        "height",
        "kind",
        "palette",
        "light_logo",
    )
    options = []
    for opt in proposal.get("options") or []:
        if isinstance(opt, dict):
            options.append([opt.get(name) for name in fields])
    payload = {
        "entity": proposal.get("entity"),
        "key": proposal.get("key"),
        "label": proposal.get("label"),
        "reason": proposal.get("reason"),
        "selected": [proposal.get(name) for name in fields],
        "options": options,
        "preview_inputs": proposal.get("preview_inputs"),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _proposal_files(proposal: dict) -> list[str]:
    rels: list[str] = []
    for option in proposal.get("options") or []:
        if not isinstance(option, dict):
            continue
        image = str(option.get("image") or "")
        if image:
            rels.append(image)
        covers = option.get("covers") or {}
        if isinstance(covers, dict):
            rels.extend(str(rel) for rel in covers.values() if rel)
    if proposal.get("current_cover"):
        rels.append(str(proposal["current_cover"]))
    return list(dict.fromkeys(rels))


def render_issue_body(
    proposal: dict,
    *,
    image_urls: dict[str, str] | None = None,
    parent_issue: int | None = None,
) -> str:
    """Render the review sub-issue markdown for one proposal."""
    urls = image_urls or {}
    label = _text(proposal.get("label") or proposal.get("entity") or proposal.get("key"))
    key = _text(proposal.get("key"))
    entity = _text(proposal.get("entity"))
    reason = str(proposal.get("reason") or "")
    trigger = TRIGGER_LABELS.get(reason, reason.replace("_", " ") or "logo review")
    options = [o for o in proposal.get("options") or [] if isinstance(o, dict)]
    marker = {
        "entity": entity,
        "key": key,
        "parent_issue": parent_issue,
        "reason": reason,
        "stamp": _proposal_stamp(proposal),
        "digest": proposal_digest(proposal),
        "options": [str(o.get("method") or "") for o in options],
    }
    lines = [
        f"<!-- citypods:city-logo-review {json.dumps(marker, sort_keys=True)} -->",
        "",
        f"## City logo review: {label}",
        "",
        f"Sub-issue of #{parent_issue} \u00b7 entity `{entity}` \u00b7 key `{key}`"
        if parent_issue
        else f"Entity `{entity}` \u00b7 key `{key}`",
        "",
        f"**Trigger:** {trigger}. The active logo or legacy seal stays in place until you "
        "approve an option.",
        "",
        "### Choose one logo option",
        DECISION_START,
    ]
    separator = " \u00b7 "
    for opt in options:
        detail = [f"{opt.get('width')} \u00d7 {opt.get('height')} px \u00b7 {opt.get('aspect')}"]
        if opt.get("light_logo"):
            detail.append("light logo: shown on a brand-color tile")
        if opt.get("recommended"):
            detail.insert(0, "recommended")
        lines.append(f"- [ ] {_choice(opt)}")
        lines.append(f"  - {separator.join(detail)}")
    lines.extend(
        [
            "- [ ] Convert logo to duotone",
            DECISION_END,
            "",
            "Tick one logo option. Tick the duotone box to turn the logo into a two-color logo "
            "with the city's palette. The banner always shows the city name, with the rest of "
            "the feed title below it.",
            "",
        ]
    )
    current_cover = str(proposal.get("current_cover") or "")
    if current_cover:
        current_url = urls.get(current_cover) or current_cover
        lines += ["### Current cover art", f"![Current cover]({_raw_url(current_url)})", ""]
    lines += ["### Option details"]
    for opt in options:
        lines += [
            "",
            f"#### {_choice(opt)}" + (" (recommended)" if opt.get("recommended") else ""),
            "",
        ]
        covers = opt.get("covers") or {}
        logo_rel = (str(covers.get("logo") or "") if isinstance(covers, dict) else "") or str(
            opt.get("image") or ""
        )
        logo_url = urls.get(logo_rel) or logo_rel
        if logo_url:
            lines += [f"![Option {opt.get('id')} logo]({_raw_url(logo_url)})", ""]
        size = (
            f"- Size: {opt.get('width')} \u00d7 {opt.get('height')} px \u00b7 "
            f"{opt.get('aspect')} ({opt.get('aspect_ratio')}) \u00b7 {opt.get('kind')}"
        )
        lines.append(size)
        palette = opt.get("palette") or {}
        if isinstance(palette, dict) and palette:
            lines.append(
                f"- Cover palette: `{palette.get('primary', '')}` primary, "
                f"`{palette.get('accent', '')}` accent"
            )
            if palette.get("duotone_dark") and palette.get("duotone_light"):
                lines.append(
                    f"- Duotone palette: `{palette.get('duotone_dark')}` and "
                    f"`{palette.get('duotone_light')}` (city palette for the two-color logo)"
                )
        if opt.get("light_logo"):
            lines.append("- Light logo: shown on a brand-color tile so it stays visible")
        source = _raw_url(str(opt.get("source_url") or ""))
        if source:
            lines.append(f"- Source: <{source}>")
        elif opt.get("method") == "existing_seal":
            lines.append("- Source: current committed seal")
        if isinstance(covers, dict) and covers:
            normal = _raw_url(urls.get(str(covers.get("normal") or "")) or covers.get("normal"))
            duotone = _raw_url(urls.get(str(covers.get("duotone") or "")) or covers.get("duotone"))
            lines += [
                "",
                "<table>",
                "<tr><th>Normal</th><th>Duotone</th></tr>",
                f'<tr><td><img src="{normal}" width="320" '
                f'alt="Option {opt.get("id")} normal"></td>'
                f'<td><img src="{duotone}" width="320" '
                f'alt="Option {opt.get("id")} duotone"></td></tr>',
                "</table>",
            ]
    lines += [
        "",
        "---",
        "Generated by the reviewed city-logo tool. Approval reads the ticked boxes from the "
        "decision block above.",
        "",
    ]
    return "\n".join(lines)


def find_review_marker(body: str) -> dict | None:
    matches = MARKER_RE.findall(body or "")
    if not matches:
        return None
    try:
        value = json.loads(matches[-1])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _decision_block(body: str) -> str:
    normalized = (body or "").replace("\r\n", "\n")
    start = normalized.rfind(DECISION_START)
    if start == -1:
        return ""
    end = normalized.find(DECISION_END, start)
    if end == -1:
        return ""
    return normalized[start + len(DECISION_START) : end]


def parse_issue_body(body: str, proposal: dict) -> dict[str, Any]:
    """Return the selected option id and duotone flag from the fixed decision block."""
    block = _decision_block(body)
    if not block:
        raise ValueError("missing city logo decision block")
    options = {
        int(o["id"]): str(o.get("method") or "").lower()
        for o in proposal.get("options") or []
        if isinstance(o, dict) and o.get("id") is not None
    }
    checked = OPTION_LINE_RE.findall(block)
    if len(checked) != 1:
        raise ValueError("select exactly one logo option")
    option_id, method = checked[0]
    option_id = int(option_id)
    if option_id not in options or options[option_id] != method.lower():
        raise ValueError(f"unknown logo option {option_id}")
    return {
        "option": option_id,
        "duotone": bool(DUOTONE_LINE_RE.search(block)),
    }


def upload_review_images(
    proposal: dict,
    proposal_dir: Path,
    storage: Any,
    *,
    entity: str | None = None,
    stamp: str | None = None,
) -> dict[str, str]:
    """Upload option and cover images to the public storage bucket; return rel -> URL."""
    entity_name = _entity_slug(entity or str(proposal.get("entity") or ""))
    stamp_text = stamp or _proposal_stamp(proposal)
    prefix = f"logo-reviews/{entity_name}/{stamp_text}"
    urls: dict[str, str] = {}
    for rel in _proposal_files(proposal):
        path = proposal_dir / rel
        if not path.exists():
            raise FileNotFoundError(f"proposal image missing: {path}")
        key = f"{prefix}/{Path(rel).name}"
        content_type = IMAGE_CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
        urls[rel] = str(storage.put_file(key, path, content_type))
    return urls


class GitHubClient:
    """Small GitHub REST client using ``GITHUB_TOKEN``/``GITHUB_REPOSITORY``."""

    def __init__(
        self,
        token: str | None = None,
        repo: str | None = None,
        *,
        api_base: str = "https://api.github.com",
        request: Callable[[str, str, dict | None], Any] | None = None,
    ):
        self.token = (
            token
            if token is not None
            else (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "")
        )
        self.repo = repo if repo is not None else os.environ.get("GITHUB_REPOSITORY", "")
        self.api_base = api_base.rstrip("/")
        self._request = request

    def _call(
        self, method: str, path: str, payload: dict | None = None, *, not_found_ok: bool = False
    ) -> Any:
        if self._request is not None:
            return self._request(method, path, payload)
        if not self.token or not self.repo:
            raise GitHubError("GITHUB_TOKEN and GITHUB_REPOSITORY are required")
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            f"{self.api_base}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            if not_found_ok and exc.code == 404:
                return {}
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise GitHubError(f"GitHub API {method} {path} failed ({exc.code}): {detail}") from exc
        except OSError as exc:
            raise GitHubError(f"GitHub API {method} {path} failed: {exc}") from exc
        return json.loads(raw) if raw else {}

    def _repo_path(self, suffix: str) -> str:
        if not self.repo:
            raise GitHubError("GITHUB_REPOSITORY is required")
        return f"/repos/{self.repo}{suffix}"

    def list_issues(self, *, labels: str, state: str = "open") -> list[dict]:
        path = self._repo_path(
            f"/issues?state={state}&labels={labels}&per_page=100&sort=created&direction=desc"
        )
        result = self._call("GET", path)
        if not isinstance(result, list):
            return []
        return [item for item in result if isinstance(item, dict)]

    def find_review_issue(self, key: str) -> dict | None:
        for issue in self.list_issues(labels=REVIEW_LABEL):
            marker = find_review_marker(str(issue.get("body") or ""))
            if marker and marker.get("key") == key:
                return issue
        return None

    def find_parent_add_city_issue(self, label: str) -> int | None:
        wanted = f"add city: {_text(label).lower()}"
        for issue in self.list_issues(labels="add-city"):
            if str(issue.get("title") or "").strip().lower() == wanted:
                number = issue.get("number")
                if isinstance(number, int):
                    return number
        return None

    def create_issue(self, *, title: str, body: str, labels: list[str]) -> dict:
        result = self._call(
            "POST",
            self._repo_path("/issues"),
            {"title": title, "body": body, "labels": labels},
        )
        if not isinstance(result, dict):
            raise GitHubError("GitHub issue create returned an unexpected response")
        return result

    def update_issue(self, number: int, *, body: str) -> dict:
        result = self._call("PATCH", self._repo_path(f"/issues/{number}"), {"body": body})
        if not isinstance(result, dict):
            raise GitHubError("GitHub issue update returned an unexpected response")
        return result

    def find_other_review_issues(self, key: str, keep_number: int) -> list[dict]:
        """Open review issues for the same key, except the issue being updated."""
        out: list[dict] = []
        for issue in self.list_issues(labels=REVIEW_LABEL, state="open"):
            number = issue.get("number")
            if not isinstance(number, int) or number == keep_number:
                continue
            marker = find_review_marker(str(issue.get("body") or ""))
            if marker and marker.get("key") == key:
                out.append(issue)
        return out

    def comment_issue(self, number: int, body: str) -> dict:
        result = self._call("POST", self._repo_path(f"/issues/{number}/comments"), {"body": body})
        return result if isinstance(result, dict) else {}

    def remove_label(self, number: int, label: str) -> None:
        path = self._repo_path(f"/issues/{number}/labels/{quote(label, safe='')}")
        self._call("DELETE", path, not_found_ok=True)

    def close_issue(self, number: int) -> dict:
        result = self._call("PATCH", self._repo_path(f"/issues/{number}"), {"state": "closed"})
        return result if isinstance(result, dict) else {}

    def add_sub_issue(self, parent_number: int, child_id: int) -> dict:
        result = self._call(
            "POST",
            self._repo_path(f"/issues/{parent_number}/sub_issues"),
            {"sub_issue_id": int(child_id)},
        )
        return result if isinstance(result, dict) else {}


def close_superseded_review_issues(github: GitHubClient, key: str, keep_number: int) -> list[int]:
    """Close older open review issues for the same logo and clear their pending label."""
    closed: list[int] = []
    for issue in github.find_other_review_issues(key, keep_number):
        number = int(issue["number"])
        if number >= keep_number:
            continue  # concurrent publish: only the newest issue survives
        try:
            github.comment_issue(
                number, f"Superseded by #{keep_number}. Closing this older logo review."
            )
            github.remove_label(number, NEEDS_LABEL)
            github.close_issue(number)
            closed.append(number)
        except Exception:
            continue
    return closed


def publish_proposal(
    store: LogoStore,
    identifier: str,
    *,
    storage: Any,
    github: GitHubClient,
    parent_issue: int | None = None,
    now: datetime | None = None,
    skip_unchanged: bool = False,
) -> dict[str, Any]:
    """Upload previews and create/update the open review sub-issue for a proposal."""
    found = store.find_proposal(identifier)
    if found is None:
        raise FileNotFoundError(f"no pending logo proposal for {identifier!r}")
    pdir, proposal = found
    key = str(proposal.get("key") or "")
    if not key:
        raise ValueError("proposal has no key")
    label = _text(proposal.get("label") or proposal.get("entity") or key)
    digest = proposal_digest(proposal)
    proposal["digest"] = digest
    existing = github.find_review_issue(key)
    existing_marker = (
        find_review_marker(str(existing.get("body") or "")) if existing is not None else None
    )
    if parent_issue is None and existing_marker:
        raw_parent = existing_marker.get("parent_issue")
        if isinstance(raw_parent, int):
            parent_issue = raw_parent
    prior_issue = proposal.get("review_issue") or {}
    prior_parent = prior_issue.get("parent_issue")
    already_linked = bool(prior_issue.get("linked")) and prior_parent == parent_issue
    if existing is not None and existing_marker and skip_unchanged:
        if existing_marker.get("digest") == digest and _published_proposal_exists(
            storage, existing_marker
        ):
            return _keep_published_issue(
                store,
                pdir,
                proposal,
                existing,
                github,
                parent_issue=parent_issue,
                already_linked=already_linked,
            )
    if existing is None and parent_issue is None:
        parent_issue = github.find_parent_add_city_issue(label)
    prefix = f"logo-reviews/{_entity_slug(str(proposal.get('entity') or ''))}/"
    prefix += _proposal_stamp(proposal)
    image_urls = upload_review_images(proposal, pdir, storage)
    body = render_issue_body(proposal, image_urls=image_urls, parent_issue=parent_issue)
    if existing is not None:
        number = int(existing["number"])
        issue = github.update_issue(number, body=body)
        issue.setdefault("number", number)
        issue.setdefault("html_url", existing.get("html_url") or "")
        issue.setdefault("id", existing.get("id"))
        action = "updated"
    else:
        issue = github.create_issue(
            title=f"City logo review: {label}",
            body=body,
            labels=[REVIEW_LABEL, NEEDS_LABEL],
        )
        action = "created"
    linked = False
    link_error = ""
    child_id = issue.get("id")
    if parent_issue and isinstance(child_id, int) and not already_linked:
        try:
            github.add_sub_issue(int(parent_issue), child_id)
            linked = True
        except Exception as exc:  # keep the issue usable; report the link failure
            link_error = str(exc)
    review_issue = {
        "number": issue.get("number"),
        "id": child_id,
        "url": issue.get("html_url") or "",
        "title": issue.get("title") or f"City logo review: {label}",
        "parent_issue": parent_issue,
        "linked": linked,
    }
    proposal["review_issue"] = review_issue
    proposal["image_urls"] = image_urls
    proposal["published_at"] = _iso(now)
    store._write_json(pdir / "proposal.json", proposal)
    storage.put_file(f"{prefix}/proposal.json", pdir / "proposal.json", "application/json")
    superseded = close_superseded_review_issues(github, key, int(issue.get("number") or 0))
    return {
        "action": action,
        "issue": review_issue,
        "linked": linked,
        "link_error": link_error,
        "image_urls": image_urls,
        "superseded": superseded,
    }


def _published_proposal_exists(storage: Any, marker: dict) -> bool:
    """True only when the marker's stamped proposal is already stored."""
    entity = str(marker.get("entity") or "")
    stamp = str(marker.get("stamp") or "")
    if not entity or not re.fullmatch(r"[0-9A-Za-z]{6,32}", stamp):
        return False
    key = f"logo-reviews/{_entity_slug(entity)}/{stamp}/proposal.json"
    try:
        return bool(storage.get_bytes(key))
    except Exception:
        return False


def _keep_published_issue(
    store: LogoStore,
    pdir: Path,
    proposal: dict,
    existing: dict,
    github: GitHubClient,
    *,
    parent_issue: int | None,
    already_linked: bool,
) -> dict[str, Any]:
    """Reuse the open issue and its existing B2 previews when nothing changed."""
    linked = bool(already_linked)
    link_error = ""
    child_id = existing.get("id")
    if parent_issue and isinstance(child_id, int) and not linked:
        try:
            github.add_sub_issue(int(parent_issue), child_id)
            linked = True
        except Exception as exc:
            link_error = str(exc)
    prior_issue = proposal.get("review_issue") or {}
    label = _text(proposal.get("label") or proposal.get("entity") or proposal.get("key"))
    title = existing.get("title") or prior_issue.get("title") or f"City logo review: {label}"
    review_issue = {
        "number": existing.get("number"),
        "id": child_id,
        "url": existing.get("html_url") or prior_issue.get("url") or "",
        "title": title,
        "parent_issue": parent_issue,
        "linked": linked,
    }
    proposal["review_issue"] = review_issue
    store._write_json(pdir / "proposal.json", proposal)
    number = int(existing.get("number") or 0)
    key = str(proposal.get("key") or "")
    return {
        "action": "unchanged",
        "issue": review_issue,
        "linked": linked,
        "link_error": link_error,
        "image_urls": proposal.get("image_urls") or {},
        "superseded": close_superseded_review_issues(github, key, number),
    }


def entry_cover_stamp(entry: dict) -> str:
    """Stable cover upload stamp for an approved manifest entry."""
    stamp = re.sub(r"[^0-9A-Za-z]+", "", str(entry.get("approved_at") or ""))[:15]
    return stamp or "approval"


def render_approval_previews(
    store: LogoStore,
    subject: LogoSubject,
    entry: dict,
    storage: Any,
    *,
    stamp: str,
) -> dict[str, str]:
    """Render normal and duotone covers from the approved logo and upload them for the PR."""
    from PIL import Image

    from citypods.artwork import logo_palette, render_logo_cover

    logo = store.image_path(entry)
    if storage is None or logo is None or not logo.exists():
        return {}
    seed = subject.author or subject.feed_title or subject.name
    with Image.open(logo) as image:
        palette = logo_palette(image, subject.colors, seed=seed)
    safe_stamp = stamp if re.fullmatch(r"[0-9A-Za-z]{6,32}", stamp or "") else "approval"
    out_dir = store.work_dir / "approval-previews" / str(entry.get("key") or subject.key)
    urls: dict[str, str] = {}
    for variant, duotone in (("normal", False), ("duotone", True)):
        dest = out_dir / f"{variant}.jpg"
        render_logo_cover(
            logo,
            dest,
            wordmark="",
            palette=palette,
            duotone=duotone,
            author=subject.author,
            feed_title=subject.feed_title,
            body=subject.body,
            colors=subject.colors,
        )
        key = f"logo-reviews/{_entity_slug(subject.entity)}/{safe_stamp}/pr-cover-{variant}.jpg"
        urls[variant] = str(storage.put_file(key, dest, "image/jpeg"))
    return urls


APPROVAL_BRANCH = "feat/city-logo-approvals"


def approval_branch() -> str:
    """Shared branch so every pending approval is collected in one open PR."""
    return APPROVAL_BRANCH


def pending_approval_entries(base_manifest: dict, head_manifest: dict) -> list[dict]:
    """Manifest logo entries added or changed against the main-branch manifest."""
    base = base_manifest.get("logos") or {}
    head = head_manifest.get("logos") or {}
    entries = [
        entry
        for key, entry in head.items()
        if isinstance(entry, dict) and (key not in base or base.get(key) != entry)
    ]
    return sorted(entries, key=lambda e: str(e.get("entity") or e.get("key") or ""))


def approval_pr_title(entries: list[dict]) -> str:
    """PR title that names every pending approval entity."""
    names = [str(entry.get("entity") or entry.get("key") or "") for entry in entries]
    names = [name for name in names if name]
    if not names:
        return "Update city logo"
    if len(names) == 1:
        return f"Update city logo: {names[0]}"
    return f"Update city logos: {', '.join(names)}"


def approval_batch_pr_body(
    entries: list[dict],
    *,
    covers_by_key: dict[str, dict[str, str]] | None = None,
) -> str:
    """PR body with review links and chosen covers for every pending approval."""
    covers_map = covers_by_key or {}
    lines = [
        "This PR collects city logo approvals from closed review issues. Each approval adds its "
        "logo image and its entry in `citypods/assets/logos/manifest.json`.",
    ]
    for entry in entries:
        label = str(entry.get("entity") or entry.get("key") or "")
        ref = _raw_url(str(entry.get("approval_ref") or ""))
        detail = [f"- Review issue: {ref}"] if ref else []
        detail += [
            f"- Option: {entry.get('option', '')}",
            f"- Duotone: {'yes' if entry.get('duotone') else 'no'}",
            f"- Method: {entry.get('method', '')}",
        ]
        lines += ["", f"### {label}", "", *detail]
        covers = covers_map.get(str(entry.get("key") or label)) or {}
        normal = _raw_url(str(covers.get("normal") or ""))
        duo = _raw_url(str(covers.get("duotone") or ""))
        if normal or duo:
            lines += [
                "",
                "| Normal | Duotone |",
                "| --- | --- |",
                f"| ![Normal cover]({normal}) | ![Duotone cover]({duo}) |",
            ]
    lines += ["", "Generated by the city logo review workflow."]
    return "\n".join(lines) + "\n"


def approval_pr_body(
    issue_url: str,
    *,
    option: int | str,
    duotone: bool,
    cover_urls: dict[str, str] | None = None,
) -> str:
    covers = cover_urls or {}
    normal = _raw_url(covers.get("normal") or "")
    duo = _raw_url(covers.get("duotone") or "")
    lines = [
        f"Approved from {issue_url} (option {option}, duotone: {str(bool(duotone)).lower()}).",
        "",
    ]
    if normal or duo:
        lines += [
            "| Normal | Duotone |",
            "| --- | --- |",
            f"| ![Normal cover]({normal}) | ![Duotone cover]({duo}) |",
            "",
        ]
    lines.append("Generated by the city logo review workflow.")
    return "\n".join(lines) + "\n"


def hydrate_proposal_from_storage(
    store: LogoStore,
    marker: dict,
    storage: Any,
) -> tuple[Path, dict]:
    """Restore a published proposal from B2 so a fresh Actions checkout can apply it."""
    key = str(marker.get("key") or "")
    entity = str(marker.get("entity") or "")
    stamp = str(marker.get("stamp") or "")
    if not key or not entity or not re.fullmatch(r"[0-9A-Za-z]{6,32}", stamp):
        raise ValueError("review issue marker is missing a valid proposal reference")
    prefix = f"logo-reviews/{_entity_slug(entity)}/{stamp}"
    got = storage.get_bytes(f"{prefix}/proposal.json")
    if not got:
        raise FileNotFoundError(f"published proposal not found in storage: {prefix}")
    try:
        proposal = json.loads(got[0].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("published proposal is not valid JSON") from exc
    if (
        not isinstance(proposal, dict)
        or str(proposal.get("key") or "") != key
        or str(proposal.get("entity") or "") != entity
    ):
        raise ValueError("published proposal does not match the review issue marker")
    pdir = store.proposal_dir(key)
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True, exist_ok=True)
    for rel in _proposal_files(proposal):
        path = Path(rel)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"unsafe proposal image path: {rel}")
        blob = storage.get_bytes(f"{prefix}/{path.name}")
        if not blob:
            raise FileNotFoundError(f"published proposal image not found: {prefix}/{path.name}")
        target = pdir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob[0])
    store._write_json(pdir / "proposal.json", proposal)
    return pdir, proposal


def apply_review_body(
    store: LogoStore,
    body: str,
    *,
    key: str | None = None,
    actor: str = "operator",
    issue_url: str = "",
    storage: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Approve the pending proposal using the checked boxes from an issue body."""
    marker = find_review_marker(body)
    if not marker:
        raise ValueError("missing city logo review marker")
    marker_key = str(marker.get("key") or "")
    marker_entity = str(marker.get("entity") or "")
    if key and key not in (marker_key, marker_entity):
        raise ValueError("issue marker does not match the requested city")
    identifier = key or marker_key or marker_entity
    marker_stamp = str(marker.get("stamp") or "")
    found = store.find_proposal(identifier)
    if found is not None and marker_stamp and _proposal_stamp(found[1]) != marker_stamp:
        if storage is None:
            raise ValueError("local proposal does not match the reviewed proposal version")
        found = None
    if found is None and storage is not None:
        found = hydrate_proposal_from_storage(store, marker, storage)
    if found is None:
        raise FileNotFoundError(f"no pending logo proposal for {identifier!r}")
    _pdir, proposal = found
    decision = parse_issue_body(body, proposal)
    entry = store.approve(
        str(proposal.get("key") or identifier),
        option=str(decision["option"]),
        duotone=decision["duotone"],
        approved_by=actor or "operator",
        approval_ref=issue_url or "github-issue",
        now=now,
    )
    return {"entry": entry, "decision": decision}
