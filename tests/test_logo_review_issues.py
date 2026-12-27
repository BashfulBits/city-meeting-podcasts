"""Tests for the GitHub sub-issue flow around city logo proposals."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime

import pytest
from PIL import Image, ImageDraw

from citypods.city_logos import LogoStore, LogoSubject, decode_image
from citypods.logo_review_issues import (
    APPROVAL_BRANCH,
    GitHubClient,
    apply_review_body,
    approval_branch,
    approval_pr_body,
    approval_pr_title,
    close_superseded_review_issues,
    entry_cover_stamp,
    find_review_marker,
    hydrate_proposal_from_storage,
    parse_issue_body,
    pending_approval_entries,
    proposal_digest,
    publish_proposal,
    render_approval_previews,
    render_issue_body,
    upload_review_images,
)
from scripts import refresh_city_logos as cli

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


def logo_png(size: int = 400, color: str = "#844d00") -> bytes:
    img = Image.new("RGB", (size, size), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle([size * 0.1, size * 0.1, size * 0.9, size * 0.9], fill=color)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def subject() -> LogoSubject:
    return LogoSubject(
        entity="fort-worth-tx",
        key="city-of-fort-worth-tx",
        name="Fort Worth",
        state="TX",
        website="https://www.fortworthtexas.gov",
        author="City of Fort Worth, TX",
        feed_title="Fort Worth \u2014 All Meetings",
        colors=("#844d00", "#5e94be"),
    )


def make_proposal(tmp_path):
    store = LogoStore(tmp_path)
    subj = subject()
    crawl = decode_image(
        logo_png(400, "#844d00"),
        source_url="https://city.example.gov/logo.png",
        method="site_crawl",
    )
    meta = decode_image(
        logo_png(256, "#045b9b"),
        source_url="https://city.example.gov/icon.png",
        method="site_metadata",
    )
    assert crawl is not None and meta is not None
    store.save_proposal(
        subj,
        crawl,
        reason="existing_seal_review",
        options=[crawl, meta],
        now=NOW,
    )
    found = store.find_proposal(subj.entity)
    assert found is not None
    return store, subj, found[1], found[0]


class FakeStorage:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.content_types: dict[str, str] = {}
        self.put_calls: list[str] = []

    def put_file(self, key: str, path, content_type: str = "") -> str:
        self.put_calls.append(key)
        self.objects[key] = path.read_bytes()
        self.content_types[key] = content_type
        return f"https://cdn.example.test/{key}"

    def get_bytes(self, key: str) -> tuple[bytes, str] | None:
        value = self.objects.get(key)
        if value is None:
            return None
        return value, "etag"


class FakeGitHub:
    def __init__(self, parent: int | None = 42):
        self.parent = parent
        self.issues: list[dict] = []
        self.created: list[dict] = []
        self.updated: list[int] = []
        self.links: list[tuple[int, int]] = []
        self.comments: list[tuple[int, str]] = []
        self.removed_labels: list[tuple[int, str]] = []
        self.closed: list[int] = []

    def _open_issues(self) -> list[dict]:
        open_issues = [issue for issue in self.issues if issue.get("state") != "closed"]
        return sorted(open_issues, key=lambda issue: int(issue.get("number") or 0), reverse=True)

    def find_review_issue(self, key: str) -> dict | None:
        for issue in self._open_issues():
            marker = find_review_marker(str(issue.get("body") or ""))
            if marker and marker.get("key") == key:
                return issue
        return None

    def find_other_review_issues(self, key: str, keep_number: int) -> list[dict]:
        out = []
        for issue in self._open_issues():
            if issue.get("number") == keep_number:
                continue
            marker = find_review_marker(str(issue.get("body") or ""))
            if marker and marker.get("key") == key:
                out.append(issue)
        return out

    def find_parent_add_city_issue(self, label: str) -> int | None:
        return self.parent if label == "Fort Worth, TX" else None

    def create_issue(self, *, title: str, body: str, labels: list[str]) -> dict:
        number = 10 + len(self.created)
        issue = {
            "number": number,
            "id": 9910 + len(self.created),
            "html_url": f"https://github.com/example/repo/issues/{number}",
            "title": title,
            "body": body,
            "labels": labels,
            "state": "open",
        }
        self.created.append(issue)
        self.issues.append(issue)
        return issue

    def update_issue(self, number: int, *, body: str) -> dict:
        self.updated.append(number)
        for issue in self.issues:
            if issue.get("number") == number:
                issue["body"] = body
                return dict(issue)
        raise AssertionError(f"unknown issue {number}")

    def add_sub_issue(self, parent_number: int, child_id: int) -> dict:
        self.links.append((parent_number, child_id))
        return {"number": child_id}

    def comment_issue(self, number: int, body: str) -> dict:
        self.comments.append((number, body))
        return {"id": len(self.comments)}

    def remove_label(self, number: int, label: str) -> None:
        self.removed_labels.append((number, label))

    def close_issue(self, number: int) -> dict:
        self.closed.append(number)
        for issue in self.issues:
            if issue.get("number") == number:
                issue["state"] = "closed"
        return {"number": number, "state": "closed"}


def test_render_issue_body_contains_marker_decisions_and_image_urls(tmp_path):
    _store, subj, proposal, _pdir = make_proposal(tmp_path)
    urls = {
        "image.png": "https://cdn.example.test/image.png",
        "option-2.png": "https://cdn.example.test/option-2.png",
        "covers/option-1-normal.jpg": "https://cdn.example.test/option-1-normal.jpg",
        "covers/option-1-duotone.jpg": "https://cdn.example.test/option-1-duotone.jpg",
        "covers/option-2-normal.jpg": "https://cdn.example.test/option-2-normal.jpg",
        "covers/option-2-duotone.jpg": "https://cdn.example.test/option-2-duotone.jpg",
    }
    body = render_issue_body(proposal, image_urls=urls, parent_issue=77)
    marker = find_review_marker(body)
    assert marker == {
        "entity": subj.entity,
        "key": subj.key,
        "parent_issue": 77,
        "reason": "existing_seal_review",
        "stamp": "20261226T120000",
        "digest": proposal_digest(proposal),
        "options": ["site_crawl", "site_metadata"],
    }
    assert "## City logo review: Fort Worth, TX" in body
    assert "Sub-issue of #77" in body
    assert "- [ ] Option 1 \u2014 site_crawl" in body
    assert "- [ ] Option 2 \u2014 site_metadata" in body
    assert "- [ ] Convert logo to duotone" in body
    assert "two-color logo" in body
    assert "city palette" in body
    assert "Show city name" not in body
    assert "https://cdn.example.test/option-1-duotone.jpg" in body
    assert body.count("https://cdn.example.test/") >= 6


def test_render_issue_body_uses_tile_preview_for_light_logo(tmp_path):
    _store, _subj, proposal, _pdir = make_proposal(tmp_path)
    option = proposal["options"][0]
    option["light_logo"] = True
    option["covers"]["logo"] = "covers/option-1-logo.png"
    urls = {
        "image.png": "https://cdn.example.test/image.png",
        "covers/option-1-logo.png": "https://cdn.example.test/option-1-logo.png",
    }
    body = render_issue_body(proposal, image_urls=urls)
    assert "![Option 1 logo](https://cdn.example.test/option-1-logo.png)" in body
    assert "![Option 1 logo](https://cdn.example.test/image.png)" not in body
    assert "light logo: shown on a brand-color tile" in body


def test_render_issue_body_labels_existing_seal_option(tmp_path):
    _store, _subj, proposal, _pdir = make_proposal(tmp_path)
    proposal["options"][0]["method"] = "existing_seal"
    proposal["options"][0]["source_url"] = ""
    body = render_issue_body(proposal)
    assert "- [ ] Option 1 \u2014 existing_seal" in body
    assert "- Source: current committed seal" in body


def test_parse_issue_body_requires_exactly_one_option_and_reads_duotone(tmp_path):
    _store, _subj, proposal, _pdir = make_proposal(tmp_path)
    base = render_issue_body(proposal)
    with pytest.raises(ValueError, match="exactly one"):
        parse_issue_body(base, proposal)

    checked = base.replace(
        "- [ ] Option 2 \u2014 site_metadata", "- [x] Option 2 \u2014 site_metadata"
    ).replace("- [ ] Convert logo to duotone", "- [x] Convert logo to duotone")
    assert parse_issue_body(checked, proposal) == {"option": 2, "duotone": True}

    both = checked.replace("- [ ] Option 1 \u2014 site_crawl", "- [x] Option 1 \u2014 site_crawl")
    with pytest.raises(ValueError, match="exactly one"):
        parse_issue_body(both, proposal)

    # A checkbox outside the fixed decision block is ignored.
    outside = "- [x] Option 1 \u2014 site_crawl\n\n" + base
    with pytest.raises(ValueError, match="exactly one"):
        parse_issue_body(outside, proposal)

    tampered = base.replace("- [ ] Option 2 \u2014 site_metadata", "- [x] Option 2 \u2014 logo_cdn")
    with pytest.raises(ValueError, match="unknown logo option"):
        parse_issue_body(tampered, proposal)


def test_upload_review_images_uses_public_review_prefix(tmp_path):
    _store, _subj, proposal, pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    urls = upload_review_images(proposal, pdir, storage)
    assert set(urls) == {
        "image.png",
        "option-2.png",
        "covers/option-1-normal.jpg",
        "covers/option-1-duotone.jpg",
        "covers/option-2-normal.jpg",
        "covers/option-2-duotone.jpg",
    }
    assert all(
        url.startswith("https://cdn.example.test/logo-reviews/fort-worth-tx/20261226T120000/")
        for url in urls.values()
    )
    assert all(url.endswith(rel.rsplit("/", 1)[-1]) for rel, url in urls.items())
    assert storage.content_types["logo-reviews/fort-worth-tx/20261226T120000/image.png"] == (
        "image/png"
    )
    assert storage.objects["logo-reviews/fort-worth-tx/20261226T120000/image.png"]


def test_publish_uploads_proposal_json_and_apply_hydrates_fresh_checkout(tmp_path):
    store, subj, proposal, _pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    github = FakeGitHub()
    publish_proposal(store, proposal["entity"], storage=storage, github=github, now=NOW)
    proposal_key = "logo-reviews/fort-worth-tx/20261226T120000/proposal.json"
    assert proposal_key in storage.objects
    assert storage.content_types[proposal_key] == "application/json"
    body = github.created[0]["body"]
    checked = body.replace(
        "- [ ] Option 2 \u2014 site_metadata", "- [x] Option 2 \u2014 site_metadata"
    ).replace("- [ ] Convert logo to duotone", "- [x] Convert logo to duotone")

    fresh = LogoStore(tmp_path / "fresh-runner")
    marker = find_review_marker(checked)
    assert marker is not None
    pdir, hydrated = hydrate_proposal_from_storage(fresh, marker, storage)
    assert hydrated["key"] == subj.key
    assert (pdir / "covers/option-1-duotone.jpg").exists()
    result = apply_review_body(fresh, checked, storage=storage, actor="reviewer", now=NOW)
    assert result["entry"]["method"] == "site_metadata"
    assert result["decision"] == {"option": 2, "duotone": True}
    assert fresh.find_proposal(subj.entity) is None


def test_refresh_publish_requires_selected_city():
    assert cli.main(["refresh", "--publish"]) == 2
    assert cli.main(["refresh", "--publish", "--city", "missing-city"]) == 2


def test_publish_retries_a_failed_sub_issue_link(tmp_path):
    class FlakyGitHub(FakeGitHub):
        def __init__(self):
            super().__init__()
            self.fail_link = True

        def add_sub_issue(self, parent_number: int, child_id: int) -> dict:
            if self.fail_link:
                raise RuntimeError("temporary link failure")
            return super().add_sub_issue(parent_number, child_id)

    store, _subj, proposal, _pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    github = FlakyGitHub()
    first = publish_proposal(store, proposal["entity"], storage=storage, github=github, now=NOW)
    assert first["linked"] is False
    assert first["link_error"] == "temporary link failure"

    github.fail_link = False
    second = publish_proposal(store, proposal["entity"], storage=storage, github=github, now=NOW)
    assert second["action"] == "updated"
    assert second["linked"] is True
    assert github.links == [(42, 9910)]


def test_apply_review_rejects_stale_local_proposal_and_uses_stored_version(tmp_path):
    store, subj, proposal, pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    github = FakeGitHub()
    publish_proposal(store, proposal["entity"], storage=storage, github=github, now=NOW)
    checked = github.created[0]["body"].replace(
        "- [ ] Option 1 \u2014 site_crawl", "- [x] Option 1 \u2014 site_crawl"
    )

    stale_path = pdir / "proposal.json"
    stale = json.loads(stale_path.read_text())
    stale["created_at"] = "2026-12-26T12:05:00+00:00"
    stale_path.write_text(json.dumps(stale))

    with pytest.raises(ValueError, match="does not match the reviewed proposal version"):
        apply_review_body(store, checked, actor="reviewer", now=NOW)

    result = apply_review_body(
        store,
        checked,
        storage=storage,
        actor="reviewer",
        issue_url="https://github.com/example/repo/issues/10",
        now=NOW,
    )
    assert result["entry"]["entity"] == subj.entity
    assert result["entry"]["method"] == "site_crawl"
    assert result["decision"] == {"option": 1, "duotone": False}


def test_publish_proposal_creates_links_and_then_updates_the_same_issue(tmp_path):
    store, _subj, proposal, _pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    github = FakeGitHub()
    outcome = publish_proposal(store, proposal["entity"], storage=storage, github=github, now=NOW)
    assert outcome["action"] == "created"
    assert outcome["linked"] is True
    assert github.links == [(42, 9910)]
    assert github.created[0]["labels"] == ["city-logo", "needs:logo-review"]
    assert "https://cdn.example.test/logo-reviews/" in github.created[0]["body"]

    first = store.find_proposal(proposal["entity"])[1]
    assert first["review_issue"]["number"] == 10
    assert first["review_issue"]["parent_issue"] == 42
    assert first["image_urls"]["image.png"].startswith("https://cdn.example.test/")

    outcome2 = publish_proposal(store, proposal["entity"], storage=storage, github=github, now=NOW)
    assert outcome2["action"] == "updated"
    assert len(github.created) == 1
    assert github.updated == [10]
    assert len(github.links) == 1


def test_apply_review_body_approves_selected_option_and_duotone(tmp_path):
    store, subj, proposal, _pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    urls = upload_review_images(proposal, _pdir, storage)
    body = render_issue_body(proposal, image_urls=urls, parent_issue=42)
    checked = body.replace(
        "- [ ] Option 2 \u2014 site_metadata", "- [x] Option 2 \u2014 site_metadata"
    ).replace("- [ ] Convert logo to duotone", "- [x] Convert logo to duotone")
    result = apply_review_body(
        store,
        checked,
        key=subj.entity,
        actor="reviewer",
        issue_url="https://github.com/example/repo/issues/10",
        now=NOW,
    )
    entry = result["entry"]
    assert result["decision"] == {"option": 2, "duotone": True}
    assert entry["method"] == "site_metadata"
    assert entry["duotone"] is True
    assert entry["approved_by"] == "reviewer"
    assert entry["approval_ref"] == "https://github.com/example/repo/issues/10"
    assert store.find_proposal(subj.entity) is None
    manifest = json.loads(store.manifest_path.read_text())
    assert manifest["logos"][subj.key]["duotone"] is True


def test_publish_skips_b2_uploads_when_the_open_review_is_unchanged(tmp_path):
    store, subj, proposal, pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    github = FakeGitHub()
    first = publish_proposal(
        store, proposal["entity"], storage=storage, github=github, now=NOW, skip_unchanged=True
    )
    assert first["action"] == "created"
    uploaded = len(storage.objects)
    upload_calls = len(storage.put_calls)

    saved_path = pdir / "proposal.json"
    saved = json.loads(saved_path.read_text())
    saved["created_at"] = "2027-01-01T06:00:00+00:00"
    saved_path.write_text(json.dumps(saved))

    second = publish_proposal(
        store, proposal["entity"], storage=storage, github=github, now=NOW, skip_unchanged=True
    )
    assert second["action"] == "unchanged"
    assert len(storage.objects) == uploaded
    assert len(storage.put_calls) == upload_calls
    assert github.updated == []

    saved = json.loads(saved_path.read_text())
    saved["options"][0]["source_sha256"] = "changed-source"
    saved_path.write_text(json.dumps(saved))
    third = publish_proposal(
        store, proposal["entity"], storage=storage, github=github, now=NOW, skip_unchanged=True
    )
    assert third["action"] == "updated"
    assert len(storage.objects) > uploaded
    assert github.updated == [10]


def test_publish_repairs_a_missing_stored_proposal_instead_of_skipping(tmp_path):
    store, _subj, proposal, _pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    github = FakeGitHub()
    publish_proposal(
        store, proposal["entity"], storage=storage, github=github, now=NOW, skip_unchanged=True
    )
    key = "logo-reviews/fort-worth-tx/20261226T120000/proposal.json"
    del storage.objects[key]
    calls = len(storage.put_calls)
    outcome = publish_proposal(
        store, proposal["entity"], storage=storage, github=github, now=NOW, skip_unchanged=True
    )
    assert outcome["action"] == "updated"
    assert key in storage.objects
    assert len(storage.put_calls) > calls


def test_proposal_digest_tracks_preview_color_changes(tmp_path):
    _store, _subj, proposal, _pdir = make_proposal(tmp_path)
    before = proposal_digest(proposal)
    proposal["preview_inputs"]["colors"] = ["#111111", "#eeeeee"]
    assert proposal_digest(proposal) != before


def test_superseded_cleanup_keeps_a_newer_concurrent_issue(tmp_path):
    _store, _subj, proposal, _pdir = make_proposal(tmp_path)
    github = FakeGitHub()
    body = render_issue_body(proposal, parent_issue=42)
    for number in (9, 11):
        github.issues.append(
            {
                "number": number,
                "id": 990 + number,
                "html_url": f"https://github.com/example/repo/issues/{number}",
                "title": "City logo review: Fort Worth, TX",
                "body": body,
                "labels": ["city-logo", "needs:logo-review"],
                "state": "open",
            }
        )
    closed = close_superseded_review_issues(github, "city-of-fort-worth-tx", 10)
    assert closed == [9]
    assert 11 not in github.closed


def test_publish_closes_duplicate_open_review_issues_and_clears_label(tmp_path):
    store, subj, proposal, _pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    github = FakeGitHub()
    body = render_issue_body(proposal, parent_issue=42)
    for number in (9, 10):
        github.issues.append(
            {
                "number": number,
                "id": 990 + number,
                "html_url": f"https://github.com/example/repo/issues/{number}",
                "title": "City logo review: Fort Worth, TX",
                "body": body,
                "labels": ["city-logo", "needs:logo-review"],
                "state": "open",
            }
        )
    outcome = publish_proposal(store, proposal["entity"], storage=storage, github=github, now=NOW)
    assert outcome["action"] == "updated"
    assert github.updated == [10]
    assert github.closed == [9]
    assert (9, "needs:logo-review") in github.removed_labels
    assert any("Superseded by #10" in text for _num, text in github.comments)
    assert subj.key == proposal["key"]


def test_refresh_selection_accepts_lists_and_all_cities(monkeypatch):
    all_subjects = cli._load_subjects(["all"])
    assert len(all_subjects) >= 5
    assert [s.entity for s in all_subjects] == sorted(s.entity for s in all_subjects)

    picked = cli._load_subjects(["fort-worth-tx, arlington-tx"])
    assert [s.entity for s in picked] == ["arlington-tx", "fort-worth-tx"]
    repeated = cli._load_subjects(["fort-worth-tx", "arlington-tx"])
    assert [s.entity for s in repeated] == ["arlington-tx", "fort-worth-tx"]

    with pytest.raises(ValueError, match="unknown city entity or key"):
        cli._load_subjects(["fort-worth-tx, missing-city"])
    assert cli.main(["refresh", "--publish", "--city", ""]) == 2


def test_apply_review_cli_builds_pr_body_with_approved_cover_previews(tmp_path, monkeypatch):
    store, _subj, proposal, _pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    github = FakeGitHub()
    publish_proposal(store, proposal["entity"], storage=storage, github=github, now=NOW)
    checked = (
        github.created[0]["body"]
        .replace("- [ ] Option 2 \u2014 site_metadata", "- [x] Option 2 \u2014 site_metadata")
        .replace("- [ ] Convert logo to duotone", "- [x] Convert logo to duotone")
    )
    body_file = tmp_path / "issue-body.md"
    body_file.write_text(checked, encoding="utf-8")
    result_file = tmp_path / "apply-result.json"
    pr_body_file = tmp_path / "pr-body.md"

    fresh_root = tmp_path / "fresh"
    fresh_store = LogoStore(fresh_root)
    monkeypatch.setattr(cli, "LogoStore", lambda *args, **kwargs: fresh_store)
    monkeypatch.setattr(cli, "b2_from_env", lambda: storage)
    issue_url = "https://github.com/example/repo/issues/10"
    code = cli.main(
        [
            "apply-review",
            "--body-file",
            str(body_file),
            "--actor",
            "reviewer",
            "--issue-url",
            issue_url,
            "--result-file",
            str(result_file),
            "--pr-body-file",
            str(pr_body_file),
        ]
    )
    assert code == 0
    result = json.loads(result_file.read_text())
    assert result["entity"] == "fort-worth-tx"
    assert result["branch"] == approval_branch()
    assert result["duotone"] is True
    manifest = json.loads(fresh_store.manifest_path.read_text())
    entry = manifest["logos"]["city-of-fort-worth-tx"]
    stamp = entry_cover_stamp(entry)
    assert set(result["covers"]) == {"normal", "duotone"}
    assert result["covers"]["normal"].endswith(
        f"/logo-reviews/fort-worth-tx/{stamp}/pr-cover-normal.jpg"
    )
    assert result["covers"]["duotone"].endswith(
        f"/logo-reviews/fort-worth-tx/{stamp}/pr-cover-duotone.jpg"
    )
    assert entry["duotone"] is True
    assert fresh_store.image_path(entry).exists()

    pr_body = pr_body_file.read_text()
    assert issue_url in pr_body
    assert "option 2" in pr_body and "duotone: true" in pr_body
    assert result["covers"]["normal"] in pr_body
    assert result["covers"]["duotone"] in pr_body
    assert pr_body == approval_pr_body(
        issue_url,
        option=2,
        duotone=True,
        cover_urls=result["covers"],
    )


def test_approval_branch_is_shared_for_every_city():
    assert approval_branch() == APPROVAL_BRANCH == "feat/city-logo-approvals"


def test_pending_approval_entries_and_title_cover_added_and_changed_entries():
    base = {
        "logos": {
            "a": {"entity": "a-tx", "duotone": False},
            "b": {"entity": "b-tx", "duotone": False},
        }
    }
    head = {
        "logos": {
            "a": {"entity": "a-tx", "duotone": False},
            "b": {"entity": "b-tx", "duotone": True},
            "c": {"entity": "c-tx", "duotone": False},
        }
    }
    entries = pending_approval_entries(base, head)
    assert [entry["entity"] for entry in entries] == ["b-tx", "c-tx"]
    assert approval_pr_title(entries) == "Update city logos: b-tx, c-tx"
    assert approval_pr_title(entries[1:]) == "Update city logo: c-tx"
    assert approval_pr_title([]) == "Update city logo"


def test_apply_review_cli_lists_all_pending_approvals_with_base_manifest(tmp_path, monkeypatch):
    store, _subj, proposal, _pdir = make_proposal(tmp_path)
    storage = FakeStorage()
    github = FakeGitHub()
    publish_proposal(store, proposal["entity"], storage=storage, github=github, now=NOW)
    checked = github.created[0]["body"].replace(
        "- [ ] Option 2 \u2014 site_metadata", "- [x] Option 2 \u2014 site_metadata"
    )
    body_file = tmp_path / "issue-body.md"
    body_file.write_text(checked, encoding="utf-8")
    result_file = tmp_path / "apply-result.json"
    pr_body_file = tmp_path / "pr-body.md"
    existing = {
        "key": "city-of-austin-tx",
        "entity": "austin-tx",
        "image": "citypods/assets/logos/city-of-austin-tx.png",
        "method": "site_crawl",
        "approval_ref": "https://github.com/example/repo/issues/8",
        "approved_at": "2026-12-26T11:00:00+00:00",
        "option": 1,
        "duotone": False,
    }
    base_manifest = tmp_path / "base-manifest.json"
    base_manifest.write_text(json.dumps({"version": 1, "logos": {}}), encoding="utf-8")

    fresh_root = tmp_path / "fresh"
    fresh_store = LogoStore(fresh_root)
    fresh_store.logo_dir.mkdir(parents=True, exist_ok=True)
    fresh_store.image_path(existing).write_bytes(logo_png(300, "#123456"))
    fresh_store.manifest_path.write_text(
        json.dumps({"version": 1, "logos": {existing["key"]: existing}}), encoding="utf-8"
    )
    monkeypatch.setattr(cli, "LogoStore", lambda *args, **kwargs: fresh_store)
    monkeypatch.setattr(cli, "b2_from_env", lambda: storage)
    issue_url = "https://github.com/example/repo/issues/10"
    code = cli.main(
        [
            "apply-review",
            "--body-file",
            str(body_file),
            "--actor",
            "reviewer",
            "--issue-url",
            issue_url,
            "--base-manifest",
            str(base_manifest),
            "--result-file",
            str(result_file),
            "--pr-body-file",
            str(pr_body_file),
        ]
    )
    assert code == 0
    result = json.loads(result_file.read_text())
    assert result["branch"] == APPROVAL_BRANCH
    assert result["title"] == "Update city logos: austin-tx, fort-worth-tx"
    manifest = json.loads(fresh_store.manifest_path.read_text())
    assert set(manifest["logos"]) == {"city-of-austin-tx", "city-of-fort-worth-tx"}
    pr_body = pr_body_file.read_text()
    assert existing["approval_ref"] in pr_body
    assert issue_url in pr_body
    assert result["covers"]["normal"] in pr_body
    assert result["covers"]["duotone"] in pr_body
    austin_stamp = entry_cover_stamp(existing)
    assert austin_stamp == "20261226T110000"
    assert f"logo-reviews/austin-tx/{austin_stamp}/pr-cover-normal.jpg" in pr_body
    assert f"logo-reviews/austin-tx/{austin_stamp}/pr-cover-duotone.jpg" in pr_body
    assert "### austin-tx" in pr_body and "### fort-worth-tx" in pr_body


def test_approval_previews_use_city_duotone_scheme(tmp_path):
    store, subj, _proposal, _pdir = make_proposal(tmp_path)
    entry = store.approve(
        subj.entity,
        option="site_metadata",
        duotone=True,
        approved_by="reviewer",
        now=NOW,
    )
    storage = FakeStorage()
    urls = render_approval_previews(store, subj, entry, storage, stamp="20261226T120000")
    assert set(urls) == {"normal", "duotone"}
    for variant in ("normal", "duotone"):
        key = f"logo-reviews/fort-worth-tx/20261226T120000/pr-cover-{variant}.jpg"
        assert urls[variant] == f"https://cdn.example.test/{key}"
        assert len(storage.objects[key]) > 1000
        assert storage.content_types[key] == "image/jpeg"


def test_github_client_posts_issue_and_links_sub_issue_id():
    calls: list[tuple[str, str, dict | None]] = []

    def request(method, path, payload):
        calls.append((method, path, payload))
        if method == "POST" and path == "/repos/example/repo/issues":
            return {"number": 5, "id": 55, "html_url": "https://github.com/example/repo/issues/5"}
        if method == "POST" and path.endswith("/sub_issues"):
            return {"number": 42}
        return {}

    client = GitHubClient(token="t", repo="example/repo", request=request)
    issue = client.create_issue(title="City logo review: Fort Worth, TX", body="b", labels=["x"])
    assert issue["id"] == 55
    client.add_sub_issue(42, issue["id"])
    assert calls[0][0] == "POST" and calls[0][2]["labels"] == ["x"]
    assert calls[1] == (
        "POST",
        "/repos/example/repo/issues/42/sub_issues",
        {"sub_issue_id": 55},
    )
