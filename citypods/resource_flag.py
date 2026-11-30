"""Default-off master flag for AI-extracted resource links (review/64, GH#2250).

Deliberately dependency-free (no pydantic): ``run`` and ``site`` import it in the render-only
environment, which does not install the enrichment extras.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

RESOURCES_PIPELINE_VERSION = "tier0-v1"
RESOLVER_TABLE_VERSION = "resolvers-v1"


def resource_links_enabled(site_config: Mapping[str, Any] | None) -> bool:
    """The default-off master flag (``resource_links.enabled``). Missing or malformed ⇒ off."""
    block = (site_config or {}).get("resource_links")
    if not isinstance(block, Mapping):
        return False
    return block.get("enabled") is True


def resource_links_rollout_families(site_config: Mapping[str, Any] | None) -> list[str]:
    block = (site_config or {}).get("resource_links")
    if not isinstance(block, Mapping):
        return []
    families = block.get("rollout_meeting_families") or []
    return [str(f) for f in families] if isinstance(families, list) else []
