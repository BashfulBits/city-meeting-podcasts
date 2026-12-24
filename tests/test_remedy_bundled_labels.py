"""A label naming several separate bodies is a bundled recording, never a joint meeting."""

from __future__ import annotations

from pathlib import Path

import pytest

from citypods.audit_remedy import REMEDY_TASK_PROMPT, bundled_label_feeds, feed_paths_by_slug
from citypods.bodies import matches, source_body_filter
from citypods.config import load_city_configs, load_site_config
from citypods.records import source_key
from citypods.remedy_dispositions import blocking_disposition, load_dispositions

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def feed_paths():
    return feed_paths_by_slug(".")


def _city(feed_paths, prefix: str) -> set[str]:
    return {slug for slug in feed_paths if slug.startswith(prefix)}


@pytest.mark.parametrize(
    "label",
    [
        # 2024-05-21: five back-to-back meetings in one recording (verified from the transcript).
        "Crime Control Prevention District, Fort Worth LDC, Central City LDC, "
        "Research & Innovation LGC, and Fort Worth HFC",
        "LDC, CCLGC, RILGC, FWHFC",
        "Local Development Corporation and Fort Worth Housing Finance Corporation",
        "Local Development Corporation, Housing Finance Corporation, and "
        "Crime Control and Prevention District",
    ],
)
def test_multi_body_labels_are_flagged(label, feed_paths) -> None:
    assert len(bundled_label_feeds(label, _city(feed_paths, "fort-worth-tx-"), feed_paths)) >= 2


@pytest.mark.parametrize(
    ("prefix", "label"),
    [
        # "and" inside one body's own name, and a comma list naming one body, are not bundles.
        ("fort-worth-tx-", "Crime Control and Prevention District Board of Directors"),
        ("fort-worth-tx-", "Fort Worth Local Development Corporation"),
        ("dallas-tx-", "Building Inspection Advisory, Examining & Appeals Boards"),
        ("dallas-tx-", "Building Inspection Advisory, Examining and Appeals Board Special Called"),
    ],
)
def test_single_body_labels_are_not_flagged(prefix, label, feed_paths) -> None:
    assert bundled_label_feeds(label, _city(feed_paths, prefix), feed_paths) == []


def test_prompt_tells_the_classifier_not_to_treat_bundles_as_joint_meetings() -> None:
    assert "recorded back to back" in REMEDY_TASK_PROMPT


def test_2024_05_21_five_body_recording_is_held_out_everywhere(feed_paths) -> None:
    """The example bundle: flagged as bundled, recorded excluded, and claimed by no feed."""
    label = (
        "Crime Control Prevention District, Fort Worth LDC, Central City LDC, "
        "Research & Innovation LGC, and Fort Worth HFC"
    )
    provider_label = f"{label} {label}"  # Granicus repeats the whole title

    assert (
        len(bundled_label_feeds(provider_label, _city(feed_paths, "fort-worth-tx-"), feed_paths))
        == 5
    )

    feeds = load_city_configs(ROOT / "config", load_site_config(ROOT / "config/site_config.yml"))
    fort_worth = [feed for feed in feeds if feed.slug.startswith("fort-worth-tx-")]
    assert [
        f.slug for f in fort_worth if matches(provider_label, source_body_filter(f.source))
    ] == []

    held = blocking_disposition(load_dispositions(ROOT), source_key(fort_worth[0]), provider_label)
    assert held is not None
    assert held.disposition == "excluded"
