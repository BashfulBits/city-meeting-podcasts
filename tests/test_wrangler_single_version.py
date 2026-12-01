"""One wrangler version everywhere (workflows, smoke assertion, city-request-intake).

Renovate bumps the workflow pins and the npm pin through separate managers; a PR that moves only
some of them breaks CI (GH#2900: the smoke job asserts the installed version exactly). The
Renovate rule groups them, and this test fails the PR if they ever diverge anyway.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
INTAKE = REPO_ROOT / "workers" / "city-request-intake"

_ACTION_PIN = re.compile(r"^\s*wranglerVersion:\s*[\"'](\d+\.\d+\.\d+)[\"']", re.MULTILINE)
_SMOKE_ASSERT = re.compile(
    r"require\(\"wrangler/package\.json\"\)\.version'\)\" = \"(\d+\.\d+\.\d+)\""
)


def _pins() -> dict[str, list[str]]:
    pins: dict[str, list[str]] = {}
    for wf in sorted(WORKFLOWS.glob("*.yml")):
        text = wf.read_text()
        found = _ACTION_PIN.findall(text) + _SMOKE_ASSERT.findall(text)
        if found:
            pins[f".github/workflows/{wf.name}"] = found
    package = json.loads((INTAKE / "package.json").read_text())
    pins["workers/city-request-intake/package.json"] = (
        [package["devDependencies"]["wrangler"]]
        if ("wrangler" in package.get("devDependencies", {}))
        else [package["dependencies"]["wrangler"]]
    )
    lock = json.loads((INTAKE / "package-lock.json").read_text())
    pins["workers/city-request-intake/package-lock.json (root)"] = [
        lock["packages"][""].get("devDependencies", {}).get("wrangler")
        or lock["packages"][""]["dependencies"]["wrangler"]
    ]
    pins["workers/city-request-intake/package-lock.json (resolved)"] = [
        lock["packages"]["node_modules/wrangler"]["version"]
    ]
    return pins


def test_every_wrangler_pin_is_the_same_version():
    pins = _pins()
    versions = {v for found in pins.values() for v in found}
    assert len(versions) == 1, f"wrangler pins diverge: {json.dumps(pins, indent=2)}"


def test_pin_discovery_has_not_rotted():
    """If a regex stops matching, the test above would pass vacuously."""
    pins = _pins()
    workflow_pins = [v for path, found in pins.items() if path.startswith(".github") for v in found]
    # 5 wranglerVersion pins + the smoke job's exact-version assertion.
    assert len(workflow_pins) >= 6, pins
    assert any(
        _SMOKE_ASSERT.search(p.read_text()) for p in WORKFLOWS.glob("worker-package-smoke.yml")
    )
