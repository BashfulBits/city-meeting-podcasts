import json
from datetime import UTC, datetime

import pytest

from citypods.chapters import episode_public_chapters
from citypods.models import Episode
from citypods.records import episode_to_record, record_to_episode
from citypods.reference_chapters import (
    build_reference_overlays,
    reference_match,
    resolve_reference_title,
)
from citypods.tags import chapter_id


@pytest.mark.parametrize(
    "title",
    [
        "Item 1",
        "Item R1",
        "Item X",
        "Item 16 (Part 1 of 2)",
        "Item D3",
        "Item 3A",
        "Items 1 & 2",
        "Items 1 &amp; 2",
    ],
)
def test_detection(title):
    assert reference_match(title)
    assert not reference_match(title + " descriptive words")
    assert not reference_match("Item of")


def test_resolution_ambiguity_header_and_readability():
    assert resolve_reference_title("Item 3A", "3. Business\na. Election of Officers") == (
        "Item 3A · Election of Officers"
    )
    assert resolve_reference_title("Item 1", "1. Header\nAGENDA\n2. Real item") is None
    assert resolve_reference_title("Item 1", "1. Header\n1. Real item") is None
    assert resolve_reference_title("Item 3A", "3. Business\na. ALL CAPS") is None
    assert resolve_reference_title("Item 3A", "3. Business\na. " + "x" * 121) is None
    assert resolve_reference_title("Items 1 &amp; 2", "1. First item\n2. Second item") == (
        "Items 1 & 2 · First item; Second item"
    )


def test_overlay_is_separate_persisted_and_default_off():
    ep = Episode(guid="a", title="Meeting", published=datetime.now(UTC), video_url="")
    ep.source_chapters = [{"start": 42, "title": "Item 3A"}]
    before = json.dumps(ep.source_chapters)
    ep.reference_chapter_overlays = build_reference_overlays(ep, "3. Business\na. Election")
    restored = record_to_episode(episode_to_record(ep))
    assert episode_public_chapters(restored)[0]["title"] == "Item 3A"
    assert episode_public_chapters(restored, include_reference_overlays=True)[0]["title"] == (
        "Item 3A · Election"
    )
    assert json.dumps(restored.source_chapters) == before


def test_overlay_preserves_identity_for_served_only_provider_chapters():
    ep = Episode(guid="a", title="Meeting", published=datetime.now(UTC), video_url="")
    ep.chapters = [{"start": 42, "title": "Item 3A"}]
    before = chapter_id(ep, ep.chapters[0], 0)
    ep.reference_chapter_overlays = build_reference_overlays(ep, "3. Business\na. Election")
    projected = episode_public_chapters(ep, include_reference_overlays=True)[0]
    assert chapter_id(ep, projected, 0) == before


def test_sidecar_and_render_hash_only_change_when_enabled():
    from citypods.feeds import chapters_json
    from citypods.records import feed_content_hash

    ep = Episode(guid="a", title="Meeting", published=datetime.now(UTC), video_url="")
    ep.uid = "meeting"
    ep.source_chapters = [{"start": 42, "title": "Item 3A"}]
    baseline = feed_content_hash([ep], "fingerprint")
    ep.reference_chapter_overlays = build_reference_overlays(ep, "3. Business\na. Election")
    assert feed_content_hash([ep], "fingerprint") == baseline
    assert feed_content_hash([ep], "fingerprint", include_reference_overlays=True) != baseline
    assert json.loads(chapters_json(ep))["chapters"][0]["title"] == "Item 3A"
    assert (
        json.loads(chapters_json(ep, include_reference_overlays=True))["chapters"][0]["title"]
        == "Item 3A · Election"
    )


def test_label_scoring_binds_label_to_candidate():
    from scripts.eval_reference_chapters import score

    report, rows = score()
    assert report["_total"]["references"] == 72
    row = dict(rows[0], correct=True)
    labeled, _ = score({row["id"]: row})
    assert labeled[row["feed"]]["precision"] == 1.0
    row["candidate"] = "a different candidate"
    with pytest.raises(ValueError, match="does not match"):
        score({row["id"]: row})


def test_identity_without_source_chapters_uses_the_supplied_served_chapter():
    ep = Episode(guid="a", title="Meeting", published=datetime.now(UTC), video_url="")
    ep.chapters = [{"start": 80, "title": "Item 3A"}, {"start": 100, "title": "Item 3B"}]
    # This supplied chapter has a source index that is not an index into the served list.
    supplied = {"start": 80, "title": "Item 3A", "source_index": 1}
    expected = chapter_id(ep, supplied, 0)
    plain = Episode(guid="b", title="Meeting", published=datetime.now(UTC), video_url="")
    assert chapter_id(plain, supplied, 0) == expected


def test_label_detail_splits_truncation_from_wrong_item():
    from scripts.eval_reference_chapters import score

    _, rows = score()
    first, second = dict(rows[0]), dict(rows[1])
    first.update(correct=False, label="truncated")
    second.update(correct=False, label="wrong")
    report, _ = score({first["id"]: first, second["id"]: second})
    stats = report[first["feed"]]
    assert stats["truncated"] >= 1 and stats["wrong_item"] >= 1
    assert stats["location_precision"] > stats["precision"]
    first["correct"] = True  # contradicts label="truncated"
    with pytest.raises(ValueError, match="contradicts"):
        score({first["id"]: first})


def test_checked_in_labels_match_the_current_candidates():
    from pathlib import Path

    from scripts.eval_reference_chapters import MAIN, score

    labels = json.loads((Path(MAIN) / "reference-title-labels.json").read_text())
    report, _ = score({row["id"]: row for row in labels})
    total_labeled = sum(v["labeled"] for k, v in report.items() if k != "_total")
    assert len(labels) == 60
    assert total_labeled <= 60


def test_location_precision_ignores_rows_without_label_detail():
    from scripts.eval_reference_chapters import score

    _, rows = score()
    plain = dict(rows[0], correct=False)  # no `label`: location unknown, not "wrong"
    report, _ = score({plain["id"]: plain})
    assert report[plain["feed"]]["location_precision"] is None


def test_wrapped_agenda_entry_is_joined_and_stops_at_the_next_item():
    agenda = "12. Authorize a contract with Acme\nfor road repair - Not to exceed $5\n13. Next"
    assert resolve_reference_title("Item 12", agenda) == (
        "Item 12 · Authorize a contract with Acme for road repair - Not to exceed $5"
    )


def test_entry_stops_at_blank_line_and_all_caps_heading():
    assert resolve_reference_title("Item 1", "1. Minutes\n\nfootnote") == "Item 1 · Minutes"
    assert resolve_reference_title("Item 1", "1. Minutes\nCONSENT AGENDA\n2. Next") == (
        "Item 1 · Minutes"
    )


def test_long_entry_uses_first_clause_then_word_boundary_ellipsis():
    clause = "Authorize a five-year service contract for janitorial services"
    tail = "- Vendor Inc., lowest responsible bidder -\n" + "filler words in this line\n" * 6
    out = resolve_reference_title("Item 5", f"5. {clause}\n{tail}")
    assert out == f"Item 5 · {clause}"
    words = "\n".join(["word word word word word word word word word word"] * 6)
    out = resolve_reference_title("Item 5", f"5. {words}")
    assert out.endswith("word…") and len(out.split(" · ", 1)[1]) <= 141
    assert not out.endswith(" …")


def test_literal_unicode_escaped_ampersand_in_provider_title_is_decoded():
    out = resolve_reference_title("Items 1 \\u0026 2", "1. First\n2. Second")
    assert out == "Items 1 & 2 · First; Second"
