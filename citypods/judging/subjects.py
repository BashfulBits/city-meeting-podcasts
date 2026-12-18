"""Stable judgment identities.

``subject_id`` must not move when an unrelated field changes. The existing review ``candidate_id``
includes the pre-labeler's decision, reason and input digest, so it changes whenever the
pre-labeler runs; it is never used here (review/53 PR3).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:24]


def _evidence_key(candidate: Mapping[str, Any]) -> list[list[Any]]:
    rows = []
    for item in candidate.get("evidence") or []:
        if isinstance(item, Mapping):
            rows.append([item.get("where"), item.get("span"), item.get("t")])
    return sorted(rows, key=lambda row: json.dumps(row, default=str))


def tag_subject_id(episode_uid: str, candidate: Mapping[str, Any]) -> str:
    return "subj-" + _digest(
        {
            "task": "tag",
            "episode_uid": episode_uid,
            "chapter_id": candidate.get("chapter_id"),
            "tag": candidate.get("id"),
            "source_kind": candidate.get("source_kind", "llm"),
            "producer": candidate.get("provider_model"),
            "rule_version": candidate.get("rule_version"),
            "evidence": _evidence_key(candidate),
        }
    )


def moment_subject_id(episode_uid: str, candidate: Mapping[str, Any]) -> str:
    return "subj-" + _digest(
        {
            "task": "moment",
            "episode_uid": episode_uid,
            "quote": candidate.get("quote"),
            "quote_start": candidate.get("quote_start"),
            "quote_end": candidate.get("quote_end"),
            "producer": candidate.get("provider_model"),
            "prompt_version": candidate.get("prompt_version"),
        }
    )


def summary_subject_id(episode_uid: str, candidate: Mapping[str, Any]) -> str:
    """A chapter's summary point: the text and the chapter it summarizes, not its prompt version."""
    return "subj-" + _digest(
        {
            "task": "summary",
            "scope": "chapter",
            "episode_uid": episode_uid,
            "chapter_id": candidate.get("chapter_id"),
            "text": candidate.get("text"),
            "producer": candidate.get("provider_model"),
        }
    )


def episode_summary_subject_id(episode_uid: str, record: Mapping[str, Any]) -> str:
    """The whole-meeting summary: its text and where it came from (single call or split merge)."""
    return "subj-" + _digest(
        {
            "task": "summary",
            "scope": "episode",
            "episode_uid": episode_uid,
            "text": record.get("text"),
            "producer": record.get("provider_model"),
            "source": record.get("source"),
        }
    )


def decision_subject_id(episode_uid: str, candidate: Mapping[str, Any]) -> str:
    """A recorded decision: the vote's place, outcome and explanation (the claim a judge reads)."""
    return "subj-" + _digest(
        {
            "task": "decision",
            "episode_uid": episode_uid,
            "chapter_id": candidate.get("chapter_id"),
            "decision_type": candidate.get("decision_type"),
            "quote": candidate.get("quote"),
            "start": candidate.get("start"),
            "end": candidate.get("end"),
            "explanation": candidate.get("explanation"),
            "producer": candidate.get("provider_model"),
        }
    )
