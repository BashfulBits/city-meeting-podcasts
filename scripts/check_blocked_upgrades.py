"""Open an issue when a security upgrade blocked by another package's pin becomes possible.

The torch and transformers advisories accepted in review/22 cannot be fixed while WhisperX pins
the versions below. Neither Dependabot nor Renovate says when that pin is lifted: their alerts are
already open and their upgrade simply does not resolve. This reads the latest release's metadata
weekly. A blocker still in place is the normal result and exits 0.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import requests
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet


@dataclass(frozen=True)
class Blocker:
    upgrade: str  # what becomes possible
    package: str  # the package whose pin blocks it
    needs: tuple[tuple[str, str], ...]  # (dependency, version the pin must admit)


# Versions are the first that fix every advisory listed for the upgrade in review/22.
BLOCKERS = (
    # WhisperX bounds torch's companions too; each must move with it.
    Blocker(
        "torch 2.13.0",
        "whisperx",
        (
            ("torch", "2.13.0"),
            ("torchaudio", "2.11.0"),
            ("torchvision", "0.28.0"),
            ("torchcodec", "0.8.0"),
        ),
    ),
    Blocker(
        "transformers 5.25.0",
        "whisperx",
        (("transformers", "5.25.0"), ("huggingface-hub", "2.4.0")),
    ),
)
# The ASR lane's platform: requirements for other platforms do not block it.
ENVIRONMENT = {
    "sys_platform": "linux",
    "platform_system": "Linux",
    "platform_machine": "x86_64",
    "python_version": "3.12",
    "python_full_version": "3.12.0",
    "extra": "",
}


def admits(requires_dist: Iterable[str], dependency: str, version: str) -> bool:
    """Whether every requirement on `dependency` that applies to the ASR lane allows `version`."""
    for text in requires_dist:
        requirement = Requirement(text)
        if requirement.name.lower().replace("_", "-") != dependency:
            continue
        if requirement.marker and not requirement.marker.evaluate(ENVIRONMENT):
            continue
        if not requirement.specifier.contains(version):
            return False
    return True


def unblocked(fetch: Callable[[str], dict[str, Any]]) -> list[tuple[Blocker, str]]:
    """Blockers whose latest release admits every needed version, with that release."""
    found = []
    for blocker in BLOCKERS:
        info = fetch(blocker.package)["info"]
        requires = info["requires_dist"] or []
        python = SpecifierSet(info.get("requires_python") or "")
        if python.contains(ENVIRONMENT["python_full_version"]) and all(
            admits(requires, name, version) for name, version in blocker.needs
        ):
            found.append((blocker, info["version"]))
    return found


def _fetch(package: str) -> dict[str, Any]:
    response = requests.get(f"https://pypi.org/pypi/{package}/json", timeout=30)
    response.raise_for_status()
    return response.json()


def _title(blocker: Blocker) -> str:
    return f"Blocked security upgrade is now possible: {blocker.upgrade}"


def _gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def open_issues(found: list[tuple[Blocker, str]], repository: str, run=_gh) -> list[str]:
    """One issue per upgrade, ever: a closed issue means a maintainer already dealt with it."""
    listed = json.loads(
        run(
            "issue", "list", "--repo", repository, "--state", "all", "--limit", "100",
            "--search", "Blocked security upgrade is now possible in:title", "--json", "title",
        )
    )  # fmt: skip
    existing = {row["title"] for row in listed}
    opened = []
    for blocker, release in found:
        title = _title(blocker)
        if title in existing:
            continue
        body = (
            f"`{blocker.package}` {release} now allows what {blocker.upgrade} needs. See the "
            "accepted-risk notes in `review/22-dependency-and-reproducibility-policy.md`, then "
            "take the upgrade through the output-affecting lane and remove this entry from "
            "`scripts/check_blocked_upgrades.py`."
        )
        run("issue", "create", "--repo", repository, "--title", title, "--body", body)
        opened.append(title)
    return opened


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repository", help="owner/name; without it, only report")
    args = parser.parse_args(argv)
    try:
        found = unblocked(_fetch)
    except requests.RequestException as exc:
        # An unreachable index is not a finding and not ours to fix; next week asks again.
        print(f"::warning::could not read PyPI: {type(exc).__name__}")
        return 0
    for blocker in BLOCKERS:
        state = "possible" if any(b == blocker for b, _ in found) else "still blocked"
        print(f"{blocker.upgrade}: {state} ({blocker.package})")
    if found and args.repository:
        for title in open_issues(found, args.repository):
            print(f"opened: {title}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
