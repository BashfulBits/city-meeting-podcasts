"""The weekly check that says when a blocked security upgrade becomes possible."""

import json

from scripts.check_blocked_upgrades import BLOCKERS, admits, open_issues, unblocked

PINNED = [
    "torch~=2.8.0",
    "huggingface-hub<1.0.0",
    "transformers>=4.48.0",
    'torchcodec<0.8.0; sys_platform == "darwin"',
]


def release(requires):
    return lambda _package: {"info": {"version": "9.0.0", "requires_dist": requires}}


def test_today_s_pins_block_both_upgrades():
    assert unblocked(release(PINNED)) == []


def test_each_upgrade_is_reported_when_its_own_pin_is_lifted():
    [(blocker, version)] = unblocked(release(["torch>=2.8", "huggingface-hub<1.0.0"]))
    assert (blocker.upgrade, version) == ("torch 2.13.0", "9.0.0")
    both = unblocked(release(["torch>=2.8", "huggingface_hub<3", "transformers>=4.48"]))
    assert [b for b, _ in both] == list(BLOCKERS)


def test_a_pin_for_another_platform_does_not_block():
    assert admits(['torch<2.0; sys_platform == "win32"'], "torch", "2.13.0")
    assert not admits(['torch<2.0; sys_platform == "linux"'], "torch", "2.13.0")


def test_an_upgrade_gets_one_issue_even_after_it_is_closed():
    calls = []

    def run(*args):
        calls.append(args)
        if args[1] == "list":
            return json.dumps([{"title": "Blocked security upgrade is now possible: torch 2.13.0"}])
        return ""

    opened = open_issues([(blocker, "9.0.0") for blocker in BLOCKERS], "o/r", run=run)
    assert opened == ["Blocked security upgrade is now possible: transformers 5.25.0"]
    assert [args[1] for args in calls] == ["list", "create"]
