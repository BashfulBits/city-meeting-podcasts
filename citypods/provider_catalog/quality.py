"""Relative model quality from Artificial Analysis (AA): informational, never a gate.

One paginated AA catalog fetch per run. A model is matched by exact identity only -- normalized
creator + model slug -- with generic naming rules instead of hand-kept per-model alias tables:
AA may prefix the creator to the slug, and release-channel/variant suffixes (`-it`, `-instruct`,
`-chat`, `-preview`, `-reasoning`) are optional on either side. An exact slug always wins; a
suffix-normalized match is used only when exactly one AA model normalizes to it, so ambiguity
stays unscored. A model AA does not know is "unscored", and the issue offers research links
rather than a guessed score. The quality bar is `reconcile.production_floor`, computed from the
models our lanes run: no model name is pinned here, because AA stops publishing an index for
older models (their rows stay listed with a null score).
"""

from __future__ import annotations

import difflib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import requests

# AA's free language-model list (checked 2026-12-29): `x-api-key` header, `?page=N`, response
# `{tier, intelligence_index_version, pagination: {page, page_size, total_pages, has_more}, data:
# [{id, name, slug, model_creator: {id, name}, evaluations:
# {artificial_analysis_intelligence_index: number|null, ...}, ...}]}`. The earlier
# `/api/v2/data/llms/models` path was retired on 2026-11-04 (HTTP 410). Attribution is required
# (the issue header links AA) and responses should be cached (one fetch per run). Failures are
# reported (the issue header shows them) instead of silently leaving every model unscored.
AA_URL = "https://artificialanalysis.ai/api/v2/language/models/free"
AA_KEY_ENV = "ARTIFICIAL_ANALYSIS_API_KEY"
AA_METRIC = "artificial_analysis_intelligence_index"
# Publisher namespaces as providers spell them -> AA's creator slug. Publisher identity, not
# per-model aliases; extend only when a publisher is spelled differently on the two sides.
CREATOR_ALIASES = {
    "deepseek-ai": "deepseek",
    "meta-llama": "meta",
    "minimaxai": "minimax",
    "mistralai": "mistral",
    "moonshotai": "kimi",
    "moonshot": "kimi",
    "qwen": "alibaba",
    "z-ai": "zai",
    "zai-org": "zai",
}
# Release-channel/variant markers that name the same evaluated model on one side only
# (backtest 2026-09-24: gemini-3.1-flash-lite ~ AA gemini-3-1-flash-lite-preview,
# gemini-3-flash-preview ~ AA gemini-3-flash, nemotron-3-nano-omni-...-reasoning ~ AA ...-a3b).
_OPTIONAL_SUFFIX = re.compile(r"-(it|instruct|chat|preview|reasoning)$")
# A mixture-of-experts size tag (`-1t-a52b`, `-30b-a3b`) restates the model, it does not name a
# different one; the active-parameter half makes a collision between two models implausible.
_SIZE_SUFFIX = re.compile(r"-\d+[bt]-a\d+b$")


def _strip_optional(slug: str) -> str:
    while (stripped := _SIZE_SUFFIX.sub("", _OPTIONAL_SUFFIX.sub("", slug))) != slug:
        slug = stripped
    return slug


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _compact(value: str) -> str:
    """Separator-free form: `m3.1`, `m3-1` and `m31` are the same model name."""
    return re.sub(r"[^a-z0-9]", "", _strip_optional(_slug(value)))


NEAR_MISS_LIMIT = 3
# Below this similarity a name is noise, not a plausible match worth a checkbox.
NEAR_MISS_MIN_RATIO = 0.55
NEAR_MISS_FAMILY_RATIO = 0.3


@dataclass
class QualityIndex:
    scores: dict[tuple[str, str], float] = field(default_factory=dict)
    error: str | None = None
    # AA's `intelligence_index_version`: scores from different versions are on different scales.
    version: str | None = None
    # AA display name per (creator, slug): a second spelling to match against.
    names: dict[tuple[str, str], str] = field(default_factory=dict)
    # Maintainer-accepted matches, "provider/model" -> (AA creator, AA slug); an exact choice
    # beats every heuristic. Entries AA no longer lists are ignored.
    aliases: dict[str, tuple[str, str]] = field(default_factory=dict)
    _by_normalized: dict[tuple[str, str], list[float]] | None = field(
        default=None, repr=False, compare=False
    )
    _by_compact: dict[tuple[str, str], set[tuple[str, str]]] | None = field(
        default=None, repr=False, compare=False
    )

    def score(
        self,
        model: str,
        *,
        creator: str | None = None,
        free_suffix: str = "",
        key: str | None = None,
        hf_name: str | None = None,
    ) -> float | None:
        """AA Intelligence Index for a provider model ID, or None if AA has no single match.

        `key` (`provider/model`) looks up a maintainer-accepted match first; `hf_name` (the
        Hugging Face repo name) only breaks a tie the generic rules leave ambiguous.
        """
        chosen = self.aliases.get(key) if key else None
        if chosen is not None and chosen in self.scores:
            return self.scores[chosen]
        exact = self._score_exact(model, creator=creator, free_suffix=free_suffix)
        if exact is not None:
            return exact
        return self._score_compact(model, creator=creator, free_suffix=free_suffix, hf_name=hf_name)

    def _creators(self, model: str, creator: str | None, free_suffix: str):
        model = model.removesuffix(free_suffix) if free_suffix else model
        namespace, _, name = model.rpartition("/")
        namespace = namespace.split("/")[-1].lower() if namespace else ""
        creators = [c for c in (CREATOR_ALIASES.get(namespace, namespace), creator) if c]
        return creators, name

    def _score_compact(self, model, *, creator, free_suffix, hf_name):
        """Same model spelled differently: AA slug or display name equal once separators go.

        Only an equality after dropping separators and release-channel markers, and only when
        exactly one AA model (within the creator) answers to it; a Hugging Face repo name may
        pick between two. Looser, similarity-based matches are suggestions, never applied.
        """
        creators, name = self._creators(model, creator, free_suffix)
        wanted = [_compact(name)]
        for candidate_creator in creators:
            wanted.append(_compact(f"{candidate_creator}-{name}"))
        index = self._compact_index()
        for candidate_creator in creators:
            hits = {hit for form in wanted for hit in index.get((candidate_creator, form), ())}
            if len(hits) > 1 and hf_name:
                # The model card's own spelling picks the AA slug that spells it the same way.
                spelled = {_slug(hf_name), f"{candidate_creator}-{_slug(hf_name)}"}
                hits = {hit for hit in hits if hit[1] in spelled} or hits
            if len(hits) == 1:
                return self.scores[next(iter(hits))]
        return None

    def _compact_index(self) -> dict[tuple[str, str], set[tuple[str, str]]]:
        if self._by_compact is None:
            index: dict[tuple[str, str], set[tuple[str, str]]] = {}
            for creator, slug in self.scores:
                for label in (slug, self.names.get((creator, slug), "")):
                    if label:
                        index.setdefault((creator, _compact(label)), set()).add((creator, slug))
                        # AA may prefix the creator to the slug or name.
                        bare = _compact(label.removeprefix(f"{creator}-"))
                        index.setdefault((creator, bare), set()).add((creator, slug))
            self._by_compact = index
        return self._by_compact

    def near_misses(
        self,
        model: str,
        *,
        creator: str | None = None,
        free_suffix: str = "",
        hf_name: str | None = None,
        limit: int = NEAR_MISS_LIMIT,
    ) -> list[dict[str, Any]]:
        """Closest AA models to an unscored one, for a maintainer to accept or reject.

        Ranked by spelling similarity (slug and display name), with a bonus for sharing the
        creator and for sharing leading name tokens. Never applied automatically.
        """
        creators, name = self._creators(model, creator, free_suffix)
        wanted = {w for w in (_compact(name), _compact(hf_name or "")) if w}
        wanted_tokens = _slug(name).split("-")
        ranked = []
        for (aa_creator, slug), value in self.scores.items():
            best = 0.0
            for label in (slug, self.names.get((aa_creator, slug), "")):
                if not label:
                    continue
                for form in {_compact(label), _compact(label.removeprefix(f"{aa_creator}-"))}:
                    for want in wanted:
                        best = max(best, difflib.SequenceMatcher(None, want, form).ratio())
            shared = 0
            for ours, theirs in zip(wanted_tokens, _slug(slug).split("-"), strict=False):
                if ours != theirs:
                    break
                shared += 1
            # A same-creator model sharing the leading name tokens (`muse-glimmer` ~ `muse-spark`)
            # is worth showing even when the rest of the spelling differs.
            family = aa_creator in creators and shared >= 1 and best >= NEAR_MISS_FAMILY_RATIO
            if best < NEAR_MISS_MIN_RATIO and not family:
                continue
            rank = best + (0.15 if aa_creator in creators else 0.0) + 0.02 * min(shared, 4)
            ranked.append(
                (rank, aa_creator, slug, self.names.get((aa_creator, slug)) or slug, value)
            )
        ranked.sort(key=lambda row: (-row[0], row[1], row[2]))
        return [
            {"creator": c, "slug": slug, "name": label, "score": value}
            for _rank, c, slug, label, value in ranked[: max(0, limit)]
        ]

    def _score_exact(
        self, model: str, *, creator: str | None = None, free_suffix: str = ""
    ) -> float | None:
        model = model.removesuffix(free_suffix) if free_suffix else model
        namespace, _, name = model.rpartition("/")
        namespace = namespace.split("/")[-1].lower() if namespace else ""
        creators = [c for c in (CREATOR_ALIASES.get(namespace, namespace), creator) if c]
        slug = _slug(name)
        for candidate_creator in creators:
            # AA sometimes prefixes the creator (`nvidia-nemotron-3-super-...`).
            variants = (slug, f"{candidate_creator}-{slug}")
            for variant in variants:
                exact = self.scores.get((candidate_creator, variant))
                if exact is not None:
                    return exact
            for variant in variants:
                matches = self._normalized().get((candidate_creator, _strip_optional(variant)))
                if matches is not None and len(matches) == 1:
                    return matches[0]
        if not creators:
            # A bare ID from a multi-publisher host (SambaNova's `gemma-4-31B-it`): accept the AA
            # model with this normalized slug only when exactly one creator has one.
            matches = [
                values
                for (_creator, slug_key), values in self._normalized().items()
                if slug_key == _strip_optional(slug)
            ]
            if len(matches) == 1 and len(matches[0]) == 1:
                return matches[0][0]
        return None

    def _normalized(self) -> dict[tuple[str, str], list[float]]:
        if self._by_normalized is None:
            index: dict[tuple[str, str], list[float]] = {}
            for (creator, slug), value in self.scores.items():
                index.setdefault((creator, _strip_optional(slug)), []).append(value)
            self._by_normalized = index
        return self._by_normalized


def fetch_quality_index(session: requests.Session) -> QualityIndex:
    """Every page of AA's catalog, or an error and no scores: a partial list is never used."""
    api_key = os.environ.get(AA_KEY_ENV)
    if not api_key:
        return QualityIndex(error=f"{AA_KEY_ENV} not set")
    path = AA_URL.split("artificialanalysis.ai", 1)[-1]
    scores: dict[tuple[str, str], float] = {}
    names: dict[tuple[str, str], str] = {}
    page = 1
    version = None
    try:
        while True:
            response = session.get(
                AA_URL, headers={"x-api-key": api_key}, params={"page": page}, timeout=30
            )
            if not response.ok:
                return QualityIndex(error=f"Artificial Analysis {path} HTTP {response.status_code}")
            payload = response.json()
            rows = payload["data"]
            if not isinstance(rows, list):
                return QualityIndex(error=f"Artificial Analysis {path} invalid data")
            scores.update(_scores(rows, names))
            page_version = str(payload.get("intelligence_index_version") or "") or None
            if page > 1 and page_version != version:
                return QualityIndex(error=f"Artificial Analysis {path} index version changed")
            version = page_version
            pagination = payload["pagination"]
            total_pages = pagination["total_pages"]
            if (
                pagination["page"] != page
                or not isinstance(pagination["has_more"], bool)
                or type(total_pages) is not int
                or total_pages < page
                or pagination["has_more"] != (page < total_pages)
                or (pagination["has_more"] and not rows)
            ):
                return QualityIndex(error=f"Artificial Analysis {path} invalid pagination")
            if not pagination["has_more"]:
                break
            page += 1
    except (requests.RequestException, ValueError, AttributeError, KeyError, TypeError) as exc:
        return QualityIndex(error=f"Artificial Analysis {path} {type(exc).__name__}")
    if not scores:
        return QualityIndex(error=f"Artificial Analysis {path} listed no Intelligence Index scores")
    return QualityIndex(scores=scores, names=names, version=version)


def _scores(
    rows: list[Mapping[str, Any]], names: dict[tuple[str, str], str] | None = None
) -> dict[tuple[str, str], float]:
    scores: dict[tuple[str, str], float] = {}
    for row in rows:
        creator_row = row.get("model_creator") or {}
        creator_name = creator_row.get("name")
        creator = _slug(creator_name) if isinstance(creator_name, str) else ""
        creator_slug = creator_row.get("slug")
        # V2 exposes publisher names, not the legacy creator slug.
        creator = {
            "mistral-ai": "mistral",
            "moonshot-ai": "kimi",
            "z-ai": "zai",
            "x-ai": "xai",
        }.get(creator, creator)
        slug = row.get("slug")
        try:
            value = float((row.get("evaluations") or {})[AA_METRIC])
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(creator_slug, str) and _slug(creator_slug):
            # AA documents the creator slug as the stable identifier; the display name is an alias.
            keys = {_slug(creator_slug), creator} - {""}
        else:
            keys = {creator} - {""}
        if keys and isinstance(slug, str) and value >= 0:
            for key in keys:
                scores[(key.lower(), slug.lower())] = value
                if names is not None and isinstance(row.get("name"), str) and row["name"]:
                    names[(key.lower(), slug.lower())] = row["name"]
    return scores
