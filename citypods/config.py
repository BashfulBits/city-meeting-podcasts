"""Load global site config and per-city YAML into validated models."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import yaml

from citypods.archive_visibility import load_archive_index, parse_archive_only
from citypods.bodies import body_key, source_body_filter, source_body_inclusions
from citypods.models import (
    DEFAULT_FULL_ARTIFACT_EPISODES,
    DEFAULT_MAX_EPISODES,
    DEFAULT_METADATA_RETENTION_EPISODES,
    City,
    FeedLifecycle,
)
from citypods.ops.workqueue import BacklogPolicy
from citypods.providers import get_provider
from citypods.publication_selection import parse_publication_selection
from citypods.records import source_key
from citypods.security import validate_city_sources, validate_source_url

# Keys that must be present AND non-empty.
REQUIRED_CITY_KEYS = (
    "slug",
    "provider",
    "source",
    "podcast_title",
    "podcast_author",
    "podcast_description",
)
# podcast_email is required by the RSS spec but many cities publish no public
# address; the key must exist but a blank value is allowed through (see PLAN.md).
PRESENT_BUT_MAY_BE_BLANK = ("podcast_email",)

# slug/aliases feed directly into output_dir / city.slug (run.py) — the same lowercase
# alphanumeric-plus-hyphen shape scripts/generate_board_cities.py's slugify() always produces.
# Rejecting anything else up front (CR2-CP-49) closes a path-traversal footgun for a trusted-but-
# fallible config author (a "../.."-laden or absolute-path slug is not a realistic operator
# input, but the guarantee should not depend on every author getting it right by hand).
_SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_EPISODE_UID_RE = re.compile(r"^[0-9a-f]{16}$")
_LIFECYCLE_STATUSES = frozenset({"active", "paused", "dormant", "retired"})
_RETENTION_POLICY_KEYS = frozenset(
    {
        "max_episodes",
        "full_artifact_episodes",
        "metadata_retention_episodes",
        "max_archive_items",
    }
)


_REMEDY_FAMILIES = {
    "tif",
    "pid",
    "bond",
    "charter",
    "redistricting",
    "public_input",
    "public_briefings",
}


def _policy_slug(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", value):
        raise ValueError("invalid policy slug")


def _policy_approval(value):
    if not isinstance(value, str):
        raise ValueError("approval_ref must be a string")
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or not re.fullmatch(r"/[^/]+/[^/]+/(issues|pull)/[0-9]+", parsed.path)
        or parsed.query
        or (
            parsed.fragment
            and not re.fullmatch(
                r"(issuecomment|discussion_r|pullrequestreview)-[0-9]+", parsed.fragment
            )
        )
    ):
        raise ValueError("approval_ref must be an HTTPS GitHub issue/PR/comment URL")


def _policy_strings(value, *, nonempty=True, distinct=True):
    if (
        not isinstance(value, list)
        or (nonempty and not value)
        or any(not isinstance(item, str) or not item.strip() for item in value)
        or (distinct and len(value) != len(set(value)))
    ):
        raise ValueError("expected distinct nonempty strings")


def validate_declaration(value, context="feed"):
    try:
        if not isinstance(value, dict) or set(value) - {
            "aggregate_family",
            "member_names",
            "identity_names",
            "policy_id",
            "version",
            "positive_case_ids",
            "negative_case_ids",
            "approval_ref",
            "template_id",
            "template_version",
        }:
            raise ValueError("unknown policy declaration keys")
        family = value.get("aggregate_family")
        if "aggregate_family" in value and (
            not isinstance(family, str) or family not in _REMEDY_FAMILIES
        ):
            raise ValueError("unknown aggregate family")
        if not family and not value.get("identity_names"):
            raise ValueError("identity-only policy requires identity_names")
        for key in ("member_names", "identity_names", "positive_case_ids", "negative_case_ids"):
            if key in value:
                _policy_strings(
                    value[key],
                    nonempty=key.endswith("case_ids") or (key == "identity_names" and not family),
                    distinct=key.endswith("case_ids"),
                )
                if key.endswith("names") and any(not body_key(n) for n in value[key]):
                    raise ValueError("empty normalized official name")
        if any(c in name for name in value.get("identity_names", []) for c in "*?"):
            raise ValueError("identity_names cannot contain wildcards")
        for keys in (("policy_id", "version", "approval_ref"), ("template_id", "template_version")):
            present = [key in value for key in keys]
            if any(present) and not all(present):
                raise ValueError("incomplete provenance tuple")
        for key in ("policy_id", "template_id"):
            if key in value:
                _policy_slug(value[key])
        for key in ("version", "template_version"):
            if key in value and (type(value[key]) is not int or value[key] < 1):
                raise ValueError("version must be a strict positive integer")
        if "approval_ref" in value:
            _policy_approval(value["approval_ref"])
        if "template_id" in value and "policy_id" not in value:
            raise ValueError("template reference requires reviewed provenance")
        if set(value.get("positive_case_ids", [])) & set(value.get("negative_case_ids", [])):
            raise ValueError("positive and negative cases overlap")
        return value
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{context}: invalid remedy_policy: {exc}") from exc


def _require_retention_int(value: object, *, key: str, source_file: Path) -> int:
    """Strictly validate one retention-policy count.

    ``int()`` alone silently accepts a malformed policy: ``int(500.9) == 500`` and
    ``int(True) == 1`` (``bool`` is an ``int`` subclass), either of which would load a
    production retention limit different from what the operator wrote. Retention values gate
    real deletion (audio demotion, eventual pruning), so a typo here must fail loudly rather
    than silently apply a different cap.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{source_file.name}: {key} must be an integer, got {value!r}")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{source_file.name}: {key} must be an integer, got {value!r}")
    return int(value)


def _validate_slug_format(slug: str, *, source_file: Path, kind: str) -> None:
    if not _SLUG_RE.match(slug):
        raise ValueError(
            f"{source_file.name}: {kind} {slug!r} must be lowercase alphanumeric segments "
            "joined by single hyphens (matches ^[a-z0-9]+(-[a-z0-9]+)*$)"
        )


def _validate_asr_workers(asr_workers: int, *, source_file: Path) -> int:
    """``stages.py`` divides ``cpu_count() / city.asr_workers`` to size per-inference thread
    pools; an operator-set ``asr_workers: 0`` reached that division at runtime mid-shard as a
    ZeroDivisionError instead of failing at config load (M1/CR2-CP-43)."""
    if asr_workers < 1:
        raise ValueError(f"{source_file.name}: asr_workers must be >= 1, got {asr_workers}")
    return asr_workers


def _validate_alignment_interpolate(value: object, *, source_file: Path) -> str:
    """Validate the post-precedence WhisperX timestamp interpolation policy."""
    if not isinstance(value, str) or value not in {"linear", "nearest", "ignore"}:
        raise ValueError(
            f"{source_file.name}: asr_alignment_interpolate must be one of "
            f"linear, nearest, ignore; got {value!r}"
        )
    return value


def _parse_source_id(raw: object, *, source_file: Path) -> str | None:
    if raw is None:
        return None
    source_id = str(raw)
    if not _SOURCE_ID_RE.fullmatch(source_id):
        raise ValueError(
            f"{source_file.name}: source_id {source_id!r} must be 1-64 lowercase "
            "alphanumeric/hyphen characters and may not start with a hyphen"
        )
    return source_id


def _parse_uid_overrides(raw: object, *, source_file: Path) -> dict[str, str]:
    """Validate reviewed replacement-provider GUID -> stable UID migration joins."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{source_file.name}: uid_overrides must be a mapping")
    overrides: dict[str, str] = {}
    targets: dict[str, str] = {}
    for raw_guid, raw_uid in raw.items():
        guid = str(raw_guid).strip()
        uid = str(raw_uid).strip()
        if not guid or len(guid) > 256 or any(ch in guid for ch in "\r\n"):
            raise ValueError(f"{source_file.name}: uid_overrides contains an invalid provider GUID")
        if not _EPISODE_UID_RE.fullmatch(uid):
            raise ValueError(
                f"{source_file.name}: uid_overrides[{guid!r}] must be a 16-character "
                "lowercase hexadecimal stable UID"
            )
        prior_guid = targets.get(uid)
        if prior_guid is not None and prior_guid != guid:
            raise ValueError(
                f"{source_file.name}: uid_overrides maps both {prior_guid!r} and {guid!r} "
                f"to stable UID {uid!r}"
            )
        overrides[guid] = uid
        targets[uid] = guid
    return overrides


def _parse_publication_notes(raw: object, *, source_file: Path) -> list[dict[str, str]]:
    """Validate exact-identity, feed-local presentation notes."""
    if not isinstance(raw, list):
        raise ValueError(f"{source_file.name}: publication_notes must be a list")
    required = {"uid", "provider_guid", "note", "approval_ref"}
    seen_uids: set[str] = set()
    parsed: list[dict[str, str]] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict) or set(entry) != required:
            raise ValueError(
                f"{source_file.name}: publication_notes[{index}] must contain exactly "
                "uid, provider_guid, note, and approval_ref"
            )
        if any(not isinstance(entry[key], str) or not entry[key] for key in required):
            raise ValueError(
                f"{source_file.name}: publication_notes[{index}] values must be non-empty strings"
            )
        uid = entry["uid"]
        if not _EPISODE_UID_RE.fullmatch(uid):
            raise ValueError(
                f"{source_file.name}: publication_notes[{index}].uid must be a 16-character "
                "lowercase hexadecimal stable UID"
            )
        if uid in seen_uids:
            raise ValueError(f"{source_file.name}: duplicate publication note UID {uid!r}")
        seen_uids.add(uid)
        parsed.append({key: entry[key] for key in ("uid", "provider_guid", "note", "approval_ref")})
    return parsed


def _parse_lifecycle(raw: object, *, source_file: Path) -> FeedLifecycle:
    if raw is None:
        return FeedLifecycle()
    if not isinstance(raw, dict):
        raise ValueError(f"{source_file.name}: lifecycle must be a mapping")

    unknown = set(raw) - {"status", "recheck_after", "reason", "evidence_url"}
    if unknown:
        raise ValueError(
            f"{source_file.name}: lifecycle has unknown keys: {', '.join(sorted(unknown))}"
        )
    status = str(raw.get("status") or "")
    if status not in _LIFECYCLE_STATUSES:
        raise ValueError(
            f"{source_file.name}: lifecycle.status must be one of "
            f"{', '.join(sorted(_LIFECYCLE_STATUSES))}, got {status!r}"
        )

    reason = str(raw.get("reason") or "").strip()
    recheck_raw = raw.get("recheck_after")
    recheck_after: date | None = None
    if recheck_raw is not None:
        try:
            recheck_after = date.fromisoformat(str(recheck_raw))
        except ValueError as exc:
            raise ValueError(
                f"{source_file.name}: lifecycle.recheck_after must be YYYY-MM-DD"
            ) from exc

    if status == "paused" and recheck_after is None:
        raise ValueError(f"{source_file.name}: paused lifecycle requires recheck_after")
    if status != "paused" and recheck_after is not None:
        raise ValueError(
            f"{source_file.name}: lifecycle.recheck_after is allowed only for paused feeds"
        )
    if status != "active" and not reason:
        raise ValueError(f"{source_file.name}: non-active lifecycle requires a reason")
    if status == "active" and reason:
        raise ValueError(f"{source_file.name}: active lifecycle may not carry a reason")

    evidence_raw = raw.get("evidence_url")
    evidence_url = str(evidence_raw).strip() if evidence_raw is not None else None
    if evidence_url:
        validate_source_url(evidence_url, resolve=False)

    return FeedLifecycle(
        status=status,
        recheck_after=recheck_after,
        reason=reason,
        evidence_url=evidence_url or None,
    )


def load_site_config(path: str | Path) -> dict:
    data = yaml.safe_load(Path(path).read_text()) or {}
    data.setdefault("defaults", {})
    # Compatibility defaults keep small/local site configs usable. The repository's production
    # policy is declared explicitly in config/site_config.yml; feed files can never override it.
    data["defaults"].setdefault("max_episodes", DEFAULT_MAX_EPISODES)
    data["defaults"].setdefault("full_artifact_episodes", DEFAULT_FULL_ARTIFACT_EPISODES)
    data["defaults"].setdefault("metadata_retention_episodes", DEFAULT_METADATA_RETENTION_EPISODES)
    # Search is a site-wide render feature, not a per-feed provider setting.  Keep the opt-out
    # explicit so a deployment that disables it also has a deterministic default.
    data["defaults"].setdefault("search", True)
    # Search reads bounded, restartable sidecars during render.  Keep that optional work from
    # turning the deploy-only phase into an unbounded job; zero deliberately disables this cap.
    data["defaults"].setdefault("search_index_budget_minutes", 20)
    return data


def load_backlog_policy(site_config: dict) -> BacklogPolicy:
    """Build the H5 backlog prioritization policy from ``backlog_priority`` / ``city_order``
    in site config. Empty/absent ⇒ the behavior-preserving identity order."""
    return BacklogPolicy.from_site_config(site_config)


def load_entity_configs(entities_dir: str | Path) -> dict[str, dict]:
    """Load ``config/cities/<slug>.yml`` entity files into a slug→raw-dict map.

    Entity files supply city-level fields (``city_website``, ``meetings_url``,
    ``state``, ``colors``) that are shared across every feed for the same entity.
    Feed YAMLs reference an entity via the ``city:`` key; explicit feed-level values
    override the entity values."""
    entities_dir = Path(entities_dir)
    entities: dict[str, dict] = {}
    if not entities_dir.is_dir():
        return entities
    for path in sorted(entities_dir.glob("*.yml")):
        if path.name.startswith("_"):
            continue  # _template.yml and friends
        slug = path.stem
        data = yaml.safe_load(path.read_text()) or {}
        entities[slug] = data
    return entities


def _build_city(
    raw: dict, defaults: dict, source_file: Path, entities: dict[str, dict] | None = None
) -> City:
    # Retention is deliberately a single site policy, not a feed setting.  A shared provider
    # source is projected independently by body, so a feed-local cap would be both misleading
    # and incapable of changing the source-level persistence behavior.  Fail old configuration
    # loudly rather than letting a legacy 25/50 limit shadow the global policy.
    legacy_retention_keys = sorted(_RETENTION_POLICY_KEYS & set(raw))
    if legacy_retention_keys:
        raise ValueError(
            f"{source_file.name}: retention is configured only in config/site_config.yml "
            f"defaults; remove feed-level {', '.join(legacy_retention_keys)}"
        )
    missing = [k for k in REQUIRED_CITY_KEYS if not raw.get(k)]
    missing += [k for k in PRESENT_BUT_MAY_BE_BLANK if k not in raw]
    if missing:
        raise ValueError(f"{source_file.name}: missing required keys: {', '.join(missing)}")

    if "remedy_policy" in raw:
        validate_declaration(raw["remedy_policy"], source_file.name)

    _validate_slug_format(raw["slug"], source_file=source_file, kind="slug")
    for alias in raw.get("aliases") or []:
        _validate_slug_format(str(alias), source_file=source_file, kind="alias")
    source_id = _parse_source_id(raw.get("source_id"), source_file=source_file)
    uid_overrides = _parse_uid_overrides(raw.get("uid_overrides"), source_file=source_file)
    publication_notes = _parse_publication_notes(
        raw["publication_notes"] if "publication_notes" in raw else [],
        source_file=source_file,
    )
    lifecycle = _parse_lifecycle(raw.get("lifecycle"), source_file=source_file)

    # Merge entity fields (city_website, meetings_url, state, colors) as base layer; explicit
    # feed-level values override them.
    entity_slug = raw.get("city")
    entity: dict = {}
    if entity_slug is not None:
        if entities is None or entity_slug not in entities:
            raise ValueError(
                f"{source_file.name}: 'city: {entity_slug}' references an unknown entity "
                f"(no config/cities/{entity_slug}.yml found)"
            )
        entity = entities[entity_slug]

    def _get(key, default=None):
        """Feed value overrides entity value, which overrides default."""
        if key in raw:
            return raw[key]
        if key in entity:
            return entity[key]
        return default

    provider = get_provider(raw["provider"])
    try:
        source_body_filter(raw["source"])
        source_body_inclusions(raw["source"])
    except ValueError as exc:
        raise ValueError(f"{source_file.name}: {exc}") from exc
    provider.validate(raw["source"])
    # SSRF/abuse gate: every source URL must be https on an allowed host (audit #S1). No DNS
    # here — the resolve/private-IP check runs at fetch time (citypods.http.GuardedHTTPAdapter).
    validate_city_sources(raw["provider"], raw["source"], _get("city_website"))

    # Like meetings_url/state, a verified companion normally belongs to the
    # city entity and is inherited by each of its body feeds.  A feed may still
    # override it explicitly for an exceptional body-specific calendar.
    aux_provider_name = _get("aux_provider")
    aux_source = _get("aux_source")
    if (aux_provider_name is None) != (aux_source is None):
        raise ValueError(f"{source_file.name}: aux_provider and aux_source must be set together")
    if aux_provider_name is not None:
        if not isinstance(aux_provider_name, str) or not aux_provider_name.strip():
            raise ValueError(f"{source_file.name}: aux_provider must be a non-empty provider name")
        if not isinstance(aux_source, dict):
            raise ValueError(f"{source_file.name}: aux_source must be a mapping")
        aux_provider = get_provider(aux_provider_name)
        aux_provider.validate(aux_source)
        validate_city_sources(aux_provider_name, aux_source, _get("city_website"))

    membership_keys = ("membership_sources", "membership_provider", "membership_source")
    membership_layer = raw if any(key in raw for key in membership_keys) else entity
    membership_sources_raw = membership_layer.get("membership_sources")
    membership_provider_name = membership_layer.get("membership_provider")
    membership_source = membership_layer.get("membership_source")
    membership_sources: list[dict] = []
    if membership_sources_raw is not None:
        if membership_provider_name is not None or membership_source is not None:
            raise ValueError(
                f"{source_file.name}: use membership_sources or "
                "membership_provider/membership_source, not both"
            )
        if not isinstance(membership_sources_raw, list) or not membership_sources_raw:
            raise ValueError(
                f"{source_file.name}: membership_sources must be a non-empty list of mappings"
            )
        for index, entry in enumerate(membership_sources_raw):
            label = f"membership_sources[{index}]"
            if not isinstance(entry, dict) or set(entry) != {"provider", "source"}:
                raise ValueError(
                    f"{source_file.name}: {label} must contain exactly provider and source"
                )
            provider_name = entry.get("provider")
            source = entry.get("source")
            if not isinstance(provider_name, str) or not provider_name.strip():
                raise ValueError(
                    f"{source_file.name}: {label}.provider must be a non-empty provider name"
                )
            if not isinstance(source, dict):
                raise ValueError(f"{source_file.name}: {label}.source must be a mapping")
            provider = get_provider(provider_name)
            validate_membership_source = getattr(provider, "validate_membership_source", None)
            if not callable(validate_membership_source):
                raise ValueError(
                    f"{source_file.name}: provider {provider_name!r} does not support membership"
                )
            validate_membership_source(source)
            validate_city_sources(provider_name, source, _get("city_website"))
            membership_sources.append({"provider": provider_name, "source": dict(source)})
        membership_provider_name = membership_sources[0]["provider"]
        membership_source = membership_sources[0]["source"]
    else:
        if (membership_provider_name is None) != (membership_source is None):
            raise ValueError(
                f"{source_file.name}: membership_provider and membership_source "
                "must be set together"
            )
        if membership_provider_name is not None:
            if (
                not isinstance(membership_provider_name, str)
                or not membership_provider_name.strip()
            ):
                raise ValueError(
                    f"{source_file.name}: membership_provider must be a non-empty provider name"
                )
            if not isinstance(membership_source, dict):
                raise ValueError(f"{source_file.name}: membership_source must be a mapping")
            membership_provider = get_provider(membership_provider_name)
            validate_membership_source = getattr(
                membership_provider, "validate_membership_source", None
            )
            if not callable(validate_membership_source):
                raise ValueError(
                    f"{source_file.name}: provider {membership_provider_name!r} "
                    "does not support membership"
                )
            validate_membership_source(membership_source)
            validate_city_sources(membership_provider_name, membership_source, _get("city_website"))
            membership_sources = [
                {"provider": membership_provider_name, "source": dict(membership_source)}
            ]

    if "slides" in raw:
        # review/61: a per-feed `slides` override; fail the load on a malformed block.
        from citypods.slides import SlidesConfigError, effective_config

        try:
            effective_config(None, raw["slides"])
        except SlidesConfigError as exc:
            raise ValueError(f"{source_file.name}: {exc}") from exc
    known = (
        set(REQUIRED_CITY_KEYS)
        | set(PRESENT_BUT_MAY_BE_BLANK)
        | {
            "city",
            "source_id",
            "uid_overrides",
            "publication_notes",
            "lifecycle",
            "aux_provider",
            "aux_source",
            "membership_provider",
            "membership_source",
            "membership_sources",
            "state",
            "city_website",
            "meetings_url",
            "podcast_language",
            "podcast_category",
            "extract_audio",
            "body_exclude",
            "colors",
            "aliases",
            "asr_enabled",
            "asr_model",
            "asr_compute_type",
            "asr_language",
            "asr_workers",
            "asr_beam_size",
            "asr_alignment_enabled",
            "asr_alignment_model",
            "asr_alignment_interpolate",
        }
    )
    try:
        max_episodes = _require_retention_int(
            defaults["max_episodes"], key="max_episodes", source_file=source_file
        )
        full_artifact_episodes = _require_retention_int(
            defaults["full_artifact_episodes"],
            key="full_artifact_episodes",
            source_file=source_file,
        )
        metadata_retention_episodes = _require_retention_int(
            defaults["metadata_retention_episodes"],
            key="metadata_retention_episodes",
            source_file=source_file,
        )
    except KeyError as exc:
        raise ValueError(
            "config/site_config.yml defaults must define max_episodes, "
            "full_artifact_episodes, and metadata_retention_episodes"
        ) from exc
    if not (0 < max_episodes <= full_artifact_episodes <= metadata_retention_episodes):
        raise ValueError(
            f"{source_file.name}: require 0 < max_episodes <= full_artifact_episodes "
            "<= metadata_retention_episodes"
        )

    city = City(
        slug=raw["slug"],
        provider=raw["provider"],
        source=raw["source"],
        podcast_title=raw["podcast_title"],
        podcast_author=raw["podcast_author"],
        podcast_email=raw["podcast_email"],
        podcast_description=raw["podcast_description"],
        source_id=source_id,
        uid_overrides=uid_overrides,
        publication_notes=publication_notes,
        lifecycle=lifecycle,
        aux_provider=aux_provider_name,
        aux_source=dict(aux_source) if isinstance(aux_source, dict) else None,
        membership_provider=membership_provider_name,
        membership_source=dict(membership_source) if isinstance(membership_source, dict) else None,
        membership_sources=membership_sources,
        city_entity=entity_slug,
        state=_get("state"),
        city_website=_get("city_website"),
        meetings_url=_get("meetings_url"),
        podcast_language=_get("podcast_language", defaults.get("podcast_language", "en-us")),
        podcast_category=_get("podcast_category", defaults.get("podcast_category", "Government")),
        max_episodes=max_episodes,
        full_artifact_episodes=full_artifact_episodes,
        metadata_retention_episodes=metadata_retention_episodes,
        extract_audio=bool(_get("extract_audio", defaults.get("extract_audio", False))),
        body_exclude=list(_get("body_exclude", defaults.get("body_exclude", []))),
        colors=[str(c) for c in _get("colors", [])],
        aliases=[str(a) for a in _get("aliases", [])],
        extra={k: v for k, v in raw.items() if k not in known},
        asr_enabled=bool(_get("asr_enabled", defaults.get("asr_enabled", True))),
        asr_model=str(_get("asr_model", defaults.get("asr_model", "large-v3-turbo"))),
        asr_compute_type=str(_get("asr_compute_type", defaults.get("asr_compute_type", "int8"))),
        asr_language=str(_get("asr_language", defaults.get("asr_language", "en"))),
        asr_workers=_validate_asr_workers(
            int(_get("asr_workers", defaults.get("asr_workers", 1))), source_file=source_file
        ),
        asr_beam_size=int(_get("asr_beam_size", defaults.get("asr_beam_size", 1))),
        asr_alignment_enabled=bool(
            _get("asr_alignment_enabled", defaults.get("asr_alignment_enabled", False))
        ),
        asr_alignment_model=str(
            _get(
                "asr_alignment_model",
                defaults.get("asr_alignment_model", "WAV2VEC2_ASR_BASE_960H"),
            )
        ),
        asr_alignment_interpolate=_validate_alignment_interpolate(
            _get("asr_alignment_interpolate", defaults.get("asr_alignment_interpolate", "linear")),
            source_file=source_file,
        ),
    )

    if "archive_only" in raw:
        try:
            parse_archive_only(raw["archive_only"])
        except ValueError as exc:
            raise ValueError(f"{source_file.name}: {exc}") from exc
    if "publication_selection" in raw:
        try:
            parse_publication_selection(
                raw["publication_selection"], source_key=source_key(city), feed_slug=city.slug
            )
        except ValueError as exc:
            raise ValueError(f"{source_file.name}: {exc}") from exc
    return city


# Top-level files/dirs the build owns directly; a feed slug/alias landing on one of these
# would write into (or be pruned alongside) the build's own reserved tree. Shared with
# run.py's _prune_stale_dirs, which must leave these alone.
RESERVED_PUBLIC_DIRS = {"audio", "assets", "data", "search", "static", ".git"}


def load_city_configs(config_dir: str | Path, defaults: dict) -> list[City]:
    """Load every feed from ``config/feeds/*.yml``, merging entity fields from
    ``config/cities/*.yml`` (referenced per feed via the ``city:`` key)."""
    # Direct library callers historically passed an empty defaults mapping. Preserve that API
    # while keeping the repository's actual policy explicit in site_config.yml.
    defaults = {
        "max_episodes": DEFAULT_MAX_EPISODES,
        "full_artifact_episodes": DEFAULT_FULL_ARTIFACT_EPISODES,
        "metadata_retention_episodes": DEFAULT_METADATA_RETENTION_EPISODES,
        **defaults,
    }
    config_dir = Path(config_dir)
    feeds_dir = config_dir / "feeds"
    entities = load_entity_configs(config_dir / "cities")
    cities: list[City] = []
    seen_slugs: set[str] = set()
    seen_source_ids: dict[str, tuple[str | None, str, dict, str]] = {}
    files: dict[str, str] = {}  # slug -> source filename, for clearer collision errors
    for path in sorted(feeds_dir.glob("*.yml")):
        if path.name.startswith("_"):
            continue  # _template.yml and friends
        raw = yaml.safe_load(path.read_text()) or {}
        city = _build_city(raw, defaults, path, entities)
        if city.slug in RESERVED_PUBLIC_DIRS:
            raise ValueError(f"{path.name}: slug {city.slug!r} collides with a reserved docs path")
        if city.slug in seen_slugs:
            raise ValueError(f"{path.name}: duplicate slug {city.slug!r}")
        seen_slugs.add(city.slug)
        if city.source_id:
            identity_source = {
                k: v
                for k, v in city.source.items()
                if k not in {"body", "body_any", "body_exact", "body_includes"}
            }
            identity = (city.city_entity, city.provider, identity_source, path.name)
            prior = seen_source_ids.get(city.source_id)
            if prior is not None and prior[:3] != identity[:3]:
                raise ValueError(
                    f"{path.name}: source_id {city.source_id!r} conflicts with {prior[3]!r}; "
                    "shared source_id values must have the same city, provider, and source "
                    "configuration apart from feed-local body selectors"
                )
            seen_source_ids[city.source_id] = identity
        files[city.slug] = path.name
        cities.append(city)

    # Aliases become redirect dirs written *after* the real feeds, so an alias that collides
    # with a real slug (or another alias) would silently overwrite a live feed with a redirect
    # stub. Reject collisions up front.
    seen_aliases: dict[str, str] = {}
    for city in cities:
        for alias in city.aliases:
            if alias in RESERVED_PUBLIC_DIRS:
                raise ValueError(
                    f"{files[city.slug]}: alias {alias!r} collides with a reserved docs path"
                )
            if alias in seen_slugs:
                raise ValueError(
                    f"{files[city.slug]}: alias {alias!r} collides with the slug of an "
                    f"existing feed (it would overwrite that feed with a redirect)"
                )
            if alias in seen_aliases:
                raise ValueError(
                    f"{files[city.slug]}: alias {alias!r} already used by {seen_aliases[alias]!r}"
                )
            seen_aliases[alias] = city.slug
    load_archive_index(cities)
    return cities


def filter_city_configs(cities: list[City], selector: str) -> list[City]:
    """Select feeds by feed slug or city-entity slug.

    Historically CLI ``--city`` matched a single feed slug. Since feeds now reference shared
    ``config/cities/<entity>.yml`` records, the documented and more useful behavior is for an entity
    slug (for example ``austin-tx``) to select every feed for that city. Preserve exact feed-slug
    selection when present so targeted one-feed runs stay stable.
    """
    by_feed = [c for c in cities if c.slug == selector]
    if by_feed:
        return by_feed
    return [c for c in cities if c.city_entity == selector]
