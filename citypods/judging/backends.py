"""Packets to dispatch jobs, and replies back to judgments (review/53 PR3).

``JevBackend`` compiles questions to BeatAPI's systemone types (validate/gate -> ``noul``, grade ->
``score``, choose -> ``choice``); ``DecisionBackend`` sends the same questions to Gemini Decision 1,
the anchor since review/58 WP9. ``ChatJudgeBackend`` asks sibling chat models through one
typed request contract, ``judge-answers-v5`` (legacy replies remain readable). Both return rows for
:mod:`citypods.judging.ledger`; an unanswered or malformed item yields no row.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from citypods.compute.base import InferenceJob
from citypods.compute.llm_policy import LLMRequestPolicy
from citypods.compute.llm_policy import estimate_tokens as estimate_message_tokens
from citypods.compute.token_count import count_typed_tokens, typed_fixed_tokens
from citypods.judging.tasks import Evidence, QuestionSpec, Subject

JUDGE_CONTRACT = "judge-answers-v1"
# New packets answer in one list per value field (see ``_array_schema``); v1 to v4 remain readable
# for older packets.
JUDGE_REQUEST_CONTRACT = "judge-answers-v5"
# The reply's list for each value field. The names sort in this order on purpose: the request is
# serialized with sorted keys and a guided decoder writes the lists in the schema's order, so the
# free-text ``picks`` must come last. As ``choices`` it came first, and GLM on NVIDIA wrote grades
# into it.
ANSWER_ARRAYS = {"verdict": "checks", "level": "grades", "choice": "picks"}
# v4's names, for replies to requests already sent.
V4_ARRAYS = {"verdict": "verdicts", "level": "levels", "choice": "choices"}
# The stored reason is trimmed to REASON_MAX after the quote check. The reply schema allows more, so
# one verbose answer cannot discard the 20 others in its packet; the prompts still ask for 300.
REASON_MAX = 300
REASON_CONTRACT_MAX = 1_000
# The output reservation sibling chat packets reserve on their route, in provider tokens.
CHAT_JUDGE_OUTPUT_RESERVATION = 2048
CHOICE_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
STABILITY_ORDER = "_s"


@dataclass(frozen=True)
class Item:
    """One question about one subject (or, for ``choose``, about one group) at one tier."""

    question: QuestionSpec
    tier: str
    evidence: Evidence
    subjects: tuple[Subject, ...]  # one subject, or the group's subjects for choose
    sample: str = "routine"
    # choose only: option letter -> subject_id, in the order asked
    options: tuple[tuple[str, str], ...] = ()
    # "" for the routine question, "_r" for a choose question asked with reversed options, "_s" for
    # a stability re-ask: the same question, differently worded and answered from scratch.
    order: str = ""
    # Set when an answer is collected from a pending marker: the qid the question was asked with.
    asked_qid: str = ""
    # Collected answers only: the number the item had in the request ("q3"), empty for a request
    # that named items by qid.
    asked_ref: str = ""
    # Collected answers only: (qid, kind) of every item in that request, empty when not all are
    # known. Needed to tell whether a shortened reply id can mean only one of them.
    asked_peers: tuple[tuple[str, str], ...] = ()
    # Most items a packet holding this one may carry, after a larger one failed; 0 means no cap.
    max_items: int = 0

    @property
    def qid(self) -> str:
        if self.asked_qid:
            return self.asked_qid
        head = (
            self.subjects[0].group
            if self.question.kind == "choose"
            else self.subjects[0].subject_id
        )
        return f"{head}:{self.question.id}{self.order}:{self.tier}"

    @property
    def question_id(self) -> str:
        return f"{self.question.id}{self.order}"

    def text(self) -> str:
        # For choose, the evidence already lists each option as "<letter>: <quote>"; subject ids
        # never reach a judge.
        if self.order == STABILITY_ORDER:
            # Review/53 PR5 stability probe: the evidence first and the question reworded and put
            # after it, so a judge that merely repeats its first reading of the layout is caught.
            return (
                f"{self.evidence.text}\n\nAnswer the following about the evidence above, from "
                f"scratch and without assuming an earlier answer: {self.question.instruction}"
            )
        return f"{self.question.instruction}\n\n{self.evidence.text}"


# Bump when what a chat judge is asked changes in a way that must not reuse earlier results
# (see Packet.recipe_hash). "3": required per-kind reply fields, including choose letters.
# "4": one flat answer object in the sent schema (see ``_wire_schema``).
# "5": one list per value field, so the wrong field cannot be written (``judge-answers-v4``).
# "6": items are numbered ``q1``, ``q2`` (models cut long qids short and the answers were lost),
# and the lists are renamed (``judge-answers-v5``, see ``ANSWER_ARRAYS``).
CHAT_REQUEST_REVISION = "6"


@dataclass(frozen=True)
class Packet:
    purpose: str
    role: str  # anchor | sibling | adjudicator
    judge_model: str
    items: tuple[Item, ...] = field(default=())
    # The size arm it was packed in (review/78 §11), for the packet record. Not part of the recipe.
    rung: str = field(default="", compare=False)

    @property
    def recipe_hash(self) -> str:
        identity = sorted(
            (item.qid, item.evidence.digest, item.question.prompt_version) for item in self.items
        )
        payload: list[Any] = [self.role, self.judge_model, identity]
        if self.role == "anchor" and self.judge_model in ("karpo-9b-fp8", "karpo-12b-fp8"):
            payload.append("karpo-tag-v1")
            if any(subject.task == "moment" for item in self.items for subject in item.subjects):
                # Moment packets sent before 2026-12-23 were rejected at launch and stay failed
                # in the dispatcher under their hash; this makes them new requests.
                payload.append("karpo-moment-2")
        if self.role != "anchor":
            # The chat request revision is part of a chat judge's identity: a packet of the same
            # items must not be answered from a result recorded under an older request (the
            # registry returns a completed record for a known recipe). JEV's hashes are unchanged.
            payload.append(CHAT_REQUEST_REVISION)
            # A reply names items by their position, so the order is part of the request: the same
            # items in another order must not be answered from this one's result.
            payload.append([item.qid for item in self.items])
        digest = hashlib.sha256(json.dumps(payload).encode()).hexdigest()
        return f"judge-{self.role}-{digest[:32]}"

    def ref(self, item: Item) -> str:
        """The name a chat request gives ``item``: its number in the packet."""
        if item.asked_qid:
            return item.asked_ref
        return f"q{self.items.index(item) + 1}"


def ensure_contract():
    """Register historical replies and the v5 request contract; return the v1 model.

    v1/v2 remain readable for existing packets. v3 requires kind and its own non-null answer
    field: a choose response cannot satisfy the schema by naming a letter only in reason.
    """
    from citypods.compute.structured import register_response_model, response_model

    try:
        lenient = response_model(JUDGE_CONTRACT)
    except ValueError:
        lenient = None
    try:
        response_model("judge-answers-v2")
        strict_registered = True
    except ValueError:
        strict_registered = False
    try:
        response_model("judge-answers-v3")
        typed_registered = True
    except ValueError:
        typed_registered = False
    try:
        response_model(JUDGE_REQUEST_CONTRACT)
        response_model("judge-answers-v4")
        arrays_registered = True
    except ValueError:
        arrays_registered = False
    if lenient is not None and strict_registered and typed_registered and arrays_registered:
        return lenient
    from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator

    class Answer(BaseModel):
        model_config = ConfigDict(extra="forbid")
        id: str = Field(min_length=1, max_length=200)
        verdict: bool | None = None  # validate: supported; gate: flagged
        level: int | None = Field(default=None, ge=0, le=10)  # grade: index into levels
        choice: str | None = Field(default=None, max_length=4)  # choose: option letter
        reason: str = Field(default="", max_length=REASON_CONTRACT_MAX)

    class Response(BaseModel):
        model_config = ConfigDict(extra="forbid")
        answers: list[Answer] = Field(max_length=100)

    class RequiredAnswer(Answer):
        reason: str = Field(max_length=REASON_CONTRACT_MAX)

    class RequiredResponse(BaseModel):
        model_config = ConfigDict(extra="forbid")
        answers: list[RequiredAnswer] = Field(max_length=100)

    if not strict_registered:
        register_response_model("judge-answers-v2", RequiredResponse)
    if not typed_registered:

        class TypedAnswer(BaseModel):
            model_config = ConfigDict(extra="forbid")
            id: str = Field(min_length=1, max_length=200)
            reason: str = Field(min_length=1, max_length=REASON_CONTRACT_MAX)

        class ValidateAnswer(TypedAnswer):
            kind: Literal["validate"]
            verdict: bool = Field(strict=True)

        class GateAnswer(TypedAnswer):
            kind: Literal["gate"]
            verdict: bool = Field(strict=True)

        class GradeAnswer(TypedAnswer):
            kind: Literal["grade"]
            level: int = Field(strict=True, ge=0, le=10)

        class ChooseAnswer(TypedAnswer):
            kind: Literal["choose"]
            choice: str = Field(pattern="^[A-Z]$")

        kinds: dict[str, type[BaseModel]] = {
            "validate": ValidateAnswer,
            "gate": GateAnswer,
            "grade": GradeAnswer,
            "choose": ChooseAnswer,
        }

        class TypedResponse(BaseModel):
            model_config = ConfigDict(extra="forbid")
            answers: list[ValidateAnswer | GateAnswer | GradeAnswer | ChooseAnswer] = Field(
                max_length=100
            )

            @classmethod
            def model_json_schema(cls, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
                return _wire_schema()

            @model_validator(mode="before")
            @classmethod
            def keep_good_answers(cls, data: Any) -> Any:
                return _collapse_repeated_answers(_drop_malformed_answers(data, kinds))

            @model_validator(mode="after")
            def unique_ids(self):
                ids = [answer.id for answer in self.answers]
                if len(ids) != len(set(ids)):
                    raise ValueError("duplicate judge answer ids")
                return self

        register_response_model("judge-answers-v3", TypedResponse)
    if not arrays_registered:

        class ArrayAnswer(BaseModel):
            model_config = ConfigDict(extra="forbid")
            id: str = Field(min_length=1, max_length=200)
            reason: str = Field(min_length=1, max_length=REASON_CONTRACT_MAX)
            verdict: None = None
            level: None = None
            choice: None = None

        class VerdictAnswer(ArrayAnswer):
            verdict: bool = Field(strict=True)

        class LevelAnswer(ArrayAnswer):
            level: int = Field(strict=True, ge=0, le=10)

        class ChoiceAnswer(ArrayAnswer):
            choice: str = Field(pattern="^[A-Z]$")

        entries = {"verdict": VerdictAnswer, "level": LevelAnswer, "choice": ChoiceAnswer}

        def array_response(names: Mapping[str, str]) -> type[BaseModel]:
            def some_answer(self):
                if not self.answers:
                    raise ValueError("no usable judge answer")
                return self

            def keep_good_answers(cls, data: Any) -> Any:
                return _keep_array_answers(data, entries, names)

            def schema(cls, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
                return _array_schema(names)

            def answers(self) -> list[ArrayAnswer]:
                return [answer for name in names.values() for answer in getattr(self, name)]

            return (
                create_model(
                    "ArrayResponse",
                    __config__=ConfigDict(extra="forbid"),
                    __validators__={
                        "keep_good_answers": model_validator(mode="before")(
                            classmethod(keep_good_answers)
                        ),
                        "some_answer": model_validator(mode="after")(some_answer),
                    },
                    **{
                        name: (list[entries[field]], Field(default_factory=list, max_length=100))
                        for field, name in names.items()
                    },
                ),
                schema,
                answers,
            )

        for contract, names in (
            (JUDGE_REQUEST_CONTRACT, ANSWER_ARRAYS),
            ("judge-answers-v4", V4_ARRAYS),
        ):
            model, schema, answers = array_response(names)
            model.model_json_schema = classmethod(schema)
            model.answers = property(answers)
            register_response_model(contract, model)
    if lenient is None:
        lenient = register_response_model(JUDGE_CONTRACT, Response)
    return lenient


def _array_schema(names: Mapping[str, str]) -> dict[str, Any]:
    """The schema sent with a judge request: one list per value field, each entry requiring it.

    One answer object for every kind cannot work: a union of per-kind objects (``anyOf``) is not
    decoded faithfully (Nemotron answered no ``choose`` question), and with every value field
    optional it wrote ``verdict`` for ``grade`` and ``choose`` too (review/78 section 9.1). Separate
    lists need no union and leave no other field to write.
    """
    text = {"type": "string", "minLength": 1}
    values: dict[str, dict[str, Any]] = {
        "verdict": {"type": "boolean"},
        "level": {"type": "integer", "minimum": 0, "maximum": 10},
        "choice": {"type": "string"},
    }

    def answers(field: str) -> dict[str, Any]:
        item = {
            "type": "object",
            "additionalProperties": False,
            "required": ["id", "reason", field],
            "properties": {
                "id": {**text, "maxLength": 200},
                "reason": {**text, "maxLength": REASON_CONTRACT_MAX},
                field: values[field],
            },
        }
        return {"type": "array", "items": item, "maxItems": 100}

    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(names.values()),
        "properties": {name: answers(field) for field, name in names.items()},
    }


def _keep_array_answers(data: Any, entries: Mapping[str, Any], names: Mapping[str, str]) -> Any:
    """Keep each list's good entries. Unknown keys (a copied ``kind``) are ignored.

    Identical repeats of an id count once. An id answered two ways within one list is dropped from
    that list, as is any entry that does not satisfy its list. An id found in two lists keeps both
    entries: only the parser knows which list the question is answered in. Nemotron, filling a
    list's minimum length, copies a ``grade`` answer into ``checks`` (review/78 section 9.2).
    """
    if not isinstance(data, Mapping):
        return data
    kept: dict[tuple[str, str], dict[str, Any]] = {}
    conflicting: set[tuple[str, str]] = set()
    for value_field, name in names.items():
        answers = data.get(name)
        for answer in answers if isinstance(answers, list) else []:
            if not isinstance(answer, Mapping):
                continue
            entry = {key: answer[key] for key in ("id", "reason", value_field) if key in answer}
            try:
                entries[value_field].model_validate(entry)
            except ValueError:
                continue
            seen = kept.setdefault((value_field, entry["id"]), entry)
            if seen[value_field] != entry[value_field]:
                conflicting.add((value_field, entry["id"]))
    lists: dict[str, list[dict[str, Any]]] = {name: [] for name in names.values()}
    for (value_field, qid), entry in kept.items():
        if (value_field, qid) not in conflicting:
            lists[names[value_field]].append(entry)
    return {**data, **lists}


def _wire_schema() -> dict[str, Any]:
    """The ``judge-answers-v3`` schema: one flat answer object for every kind.

    Replies are still validated per kind. A union of per-kind objects (``anyOf``) is not enforced
    faithfully by every provider's decoder: Nemotron on NVIDIA never produced the fourth branch,
    so it answered no ``choose`` question (0 of 252 sampled, 2026-12-26; 10 of 10 with this one).
    """
    text = {"type": "string", "minLength": 1}
    answer = {
        "type": "object",
        "additionalProperties": False,
        "required": ["id", "reason", "kind"],
        "properties": {
            "id": {**text, "maxLength": 200},
            "reason": {**text, "maxLength": REASON_CONTRACT_MAX},
            "kind": {"type": "string", "enum": list(ANSWER_FIELD)},
            "verdict": {"type": "boolean"},
            "level": {"type": "integer", "minimum": 0, "maximum": 10},
            "choice": {"type": "string"},
        },
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["answers"],
        "properties": {"answers": {"type": "array", "items": answer, "maxItems": 100}},
    }


def _drop_malformed_answers(data: Any, kinds: Mapping[str, Any]) -> Any:
    """Keep the answers that satisfy their own kind, so one bad answer does not lose a packet.

    A dropped question is asked again. Other kinds' value fields are removed first. A reply with no
    good answer is returned unchanged and fails validation.
    """
    answers = data.get("answers") if isinstance(data, Mapping) else None
    if not isinstance(answers, list):
        return data
    kept = []
    for answer in answers:
        if not isinstance(answer, Mapping) or not isinstance(answer.get("kind"), str):
            continue
        model = kinds.get(answer["kind"])
        if model is None:
            continue
        own = ANSWER_FIELD[answer["kind"]]
        others = {"verdict", "level", "choice"} - {own}
        answer = {key: value for key, value in answer.items() if key not in others}
        try:
            model.model_validate(answer)
        except ValueError:
            continue
        kept.append(answer)
    return {**data, "answers": kept} if kept else data


def _collapse_repeated_answers(data: Any) -> Any:
    """Keep the good answers of a reply that repeats ids, as a looping model does.

    Identical repeats count once. An id answered two ways is dropped, so its question is asked
    again. A reply with nothing left is returned unchanged and fails the unique-id check.
    """
    answers = data.get("answers") if isinstance(data, Mapping) else None
    if not isinstance(answers, list):
        return data
    first: dict[str, Mapping[str, Any]] = {}
    conflicting: set[str] = set()
    repeated = False
    for answer in answers:
        if not isinstance(answer, Mapping) or not isinstance(answer.get("id"), str):
            return data  # not an answer: leave it for the schema to reject
        seen = first.setdefault(answer["id"], answer)
        if seen is answer:
            continue
        repeated = True
        # The reason's wording may differ between repeats; the judgment may not.
        if any(seen.get(key) != answer.get(key) for key in ("kind", "verdict", "level", "choice")):
            conflicting.add(answer["id"])
    kept = [answer for qid, answer in first.items() if qid not in conflicting]
    if not repeated or not kept:
        return data
    return {**data, "answers": kept}


def parse_chat_response(output: Any) -> Any:
    """Decode chat JSON, including a lone closing Markdown fence some routes append.

    Only remove that final fence when the response starts as an object. The JSON decoder still
    rejects an incomplete object or trailing prose; this never infers a missing answer field.
    """
    from citypods.compute.structured import parse_structured_json

    content = output["choices"][0]["message"]["content"]
    if isinstance(content, str):
        text = content.strip()
        if text.startswith("{") and text.endswith("```"):
            content = text[:-3].rstrip()
    return parse_structured_json(content, context="judge response")


def reply_contract(raw: Mapping[str, Any]) -> str:
    """The contract a decoded judge reply was written against, told by its shape.

    Typed replies must satisfy their per-kind contract: only older replies without ``kind`` use the
    legacy parser, so a malformed v3 answer cannot downgrade to v1.
    """
    if any(name in raw for name in ANSWER_ARRAYS.values()):
        return JUDGE_REQUEST_CONTRACT
    if any(name in raw for name in V4_ARRAYS.values()):
        return "judge-answers-v4"
    if any(isinstance(a, dict) and "kind" in a for a in raw.get("answers", [])):
        return "judge-answers-v3"
    return JUDGE_CONTRACT


def _policy(purpose: str, model: str) -> LLMRequestPolicy:
    return LLMRequestPolicy(
        allowed_models=(model,),
        allow_paid=False,
        purpose=purpose,
        queue_only=True,
        timeout_class="long",
    )


def _row(packet: Packet, item: Item, subject: Subject, **values: Any) -> dict[str, Any]:
    return {
        "task": subject.task,
        "subject_id": subject.subject_id,
        "question_id": item.question_id,
        "kind": item.question.kind,
        "judge_model": packet.judge_model,
        "judge_role": packet.role,
        "prompt_version": item.question.prompt_version,
        "context_tier": item.tier,
        "evidence_digest": item.evidence.digest,
        "packet_id": packet.recipe_hash,
        "sample": item.sample,
        "probabilities": None,
        "confidence": None,
        "reason": None,
        "quote_valid": None,
        **values,
    }


# The JEV route the Worker serves (config/provider_limits.yml) and its measured input ceiling, in
# the provider's token units. A test pins both to the catalog so they cannot drift apart.
JEV_ROUTE_ID = "beatapi_jev_1_13_free"
JEV_HARD_INPUT_CEILING = 58_000
# The Worker multiplies a job's chars/4 estimate by the route's input ratio before comparing it
# with the ceiling (workers/llm-dispatch-v2/src/calibration.js). The ratio is learned, so a packet
# is sized with the Worker's own figure plus a margin for its p95 tail; when the figure cannot be
# read the packer assumes JEV counts 25% more tokens than chars/4.
JEV_UNMEASURED_RATIO = 1.25
JEV_RATIO_MARGIN = 1.05
# With real token counts the only error left is a few tokens per request.
COUNTED_PACK_SHARE = 0.98


# Gemini Decision 1 (review/58 WP9), the anchor since BeatAPI retired free JEV on 2026-11-05. Its
# 262,144-token context is not the binding limit: the route's TPM is (50,000 published, 45,000 after
# the compiler's estimate buffer), so the ceiling below is that budget and a test pins it to the
# catalog. The Worker speaks the endpoint (api_shape ``decisions``); the job payload is JEV's.
JEV_MODEL = "typesafe/jev-1.13"
DECISION_MODEL = "gemini/gemini-decision-1"
DECISION_ROUTE_ID = "gemini_decision_1_primary"
DECISION_HARD_INPUT_CEILING = 49_000

# Perplexity Decider V1.3 on OpenRouter's free tier (review/58 12.9), the non-Google anchor for the
# Google-produced entries Gemini Decision 1 may not judge. 262,144-token context, no published TPM;
# the ceiling matches Gemini's so a packet sized for either anchor fits both. The Worker speaks
# ``POST /api/alpha/decisions`` (api_shape ``openrouter_decisions``); the job payload is JEV's.
DECIDER_MODEL = "perplexity/pplx-decider-v1.3"
DECIDER_ROUTE_ID = "openrouter_pplx_decider_v1_3_free"
DECIDER_HARD_INPUT_CEILING = 45_000


def _jev_question(item: Item) -> dict[str, Any]:
    kind = item.question.kind
    if kind in ("validate", "gate"):
        return {"type": "noul", "instructions": item.text(), "criteria": {}}
    if kind == "grade":
        return {
            "type": "score",
            "instructions": item.text(),
            "criteria": list(item.question.levels),
        }
    return {
        "type": "choice",
        "instructions": item.text(),
        "criteria": {letter: f"Quote {letter}" for letter, _ in item.options},
    }


# The probability at which a Decider sibling's tag reading counts as "supported": the best fit
# against the strict human labels of the #3246 cohort (review/58). Moment questions use 0.5; the
# labelled moments held no bad clip to fit against.
DECIDER_SIBLING_TAG_THRESHOLD = 0.22


class JevBackend:
    """The anchor's typed questions (noul / score / choice), as JEV's systemone endpoint takes them.

    :class:`DecisionBackend` reuses all of it for Gemini Decision 1: the Worker's ``decisions``
    shape turns the same payload into Google's request and maps the reply back (review/58 WP9)."""

    role = "anchor"
    max_question_tokens = 28_000
    max_items = 60
    output_reservation = 1_024  # within the route's 4,096 output reservation (Slice 3a fit)
    hard_input_ceiling = JEV_HARD_INPUT_CEILING
    route_id = JEV_ROUTE_ID
    # The model whose own tokenizer sizes packets, once ``use_token_counts`` finds one.
    counting_model: str | None = None
    _fixed_tokens = 0
    _base_fixed_tokens = 0

    def use_token_counts(self, model: str, *, token_limit: int | None = None) -> None:
        """Size packets by ``model``'s real token count instead of chars/4 times a ratio.

        Karpo reads every question twice, so its real count is far above that estimate. Without
        a tokenizer for the model nothing changes. ``token_limit`` is the Worker's counted
        packing ceiling for the route (output budget already reserved where it applies).
        """
        fixed = typed_fixed_tokens(model, include_offset=True)
        base_fixed = typed_fixed_tokens(model)
        if fixed is None or base_fixed is None:
            return
        ceiling = self.hard_input_ceiling - self.output_reservation
        if isinstance(token_limit, int) and not isinstance(token_limit, bool) and token_limit > 0:
            ceiling = min(ceiling, token_limit)
        if ceiling <= 0:
            return
        self.counting_model = model
        self._fixed_tokens = fixed
        self._base_fixed_tokens = base_fixed
        self.max_total_tokens = max(1, int(ceiling * COUNTED_PACK_SHARE) - fixed)
        self.max_question_tokens = min(type(self).max_question_tokens, self.max_total_tokens)

    def __init__(self, input_ratio: float | None = None) -> None:
        """Size packets so the Worker admits them: the whole packet, as the producer will
        estimate it, times the route's input ratio must stay within the hard input ceiling.

        The first PR4 runs measured only each item's text, so every packet near the limit was
        over the ceiling once the JSON the producer actually sends was counted (about 45 of 110
        anchor packets a run failed as ``job_unroutable`` or ``input_over_route_ceiling``)."""
        ratio = max(1.0, float(input_ratio)) if input_ratio else JEV_UNMEASURED_RATIO
        self.input_ratio = ratio
        self.max_total_tokens = int(self.hard_input_ceiling / (ratio * JEV_RATIO_MARGIN))
        self.max_question_tokens = min(type(self).max_question_tokens, self.max_total_tokens)

    def item_tokens(self, item: Item) -> int:
        """The item's share of the request the producer estimates: its question as serialized."""
        if self.counting_model:
            request = {"state": {}, "questions": {item.qid: _jev_question(item)}}
            # Both sides exclude the learned offset so a later offset refresh cannot change a
            # packet that use_token_counts already sized.
            counted = count_typed_tokens(self.counting_model, request)
            if counted is not None:
                return counted - self._base_fixed_tokens
        return estimate_tokens(json.dumps({item.qid: _jev_question(item)}, sort_keys=True))

    def build(self, packet: Packet) -> InferenceJob:
        questions: dict[str, Any] = {item.qid: _jev_question(item) for item in packet.items}
        return InferenceJob(
            task="judge",
            inputs={
                "systemone": {"state": {}, "questions": questions},
                "llm_policy": _policy(packet.purpose, packet.judge_model),
                "packet": {"items": len(packet.items), "splittable": len(packet.items) > 1},
                "max_tokens": self.output_reservation,
            },
            recipe_hash=packet.recipe_hash,
        )

    def parse(self, packet: Packet, output: Any) -> list[tuple[Subject, dict[str, Any]]]:
        answers = output.get("answers") if isinstance(output, Mapping) else None
        if not isinstance(answers, Mapping):
            return []
        rows: list[tuple[Subject, dict[str, Any]]] = []
        for item in packet.items:
            answer = answers.get(item.qid)
            if not isinstance(answer, Mapping):
                continue
            kind = item.question.kind
            try:
                if kind in ("validate", "gate"):
                    value: Any = float(answer["noul"])
                    if not 0.0 <= value <= 1.0:
                        continue
                    # Gemini Decision 1 gives a confidence on every answer; JEV gave none on noul.
                    extra: dict[str, Any] = {"confidence": answer.get("confidence")}
                elif kind == "grade":
                    value = _score_value(answer["score"], item.question.levels)
                    extra = {
                        "probabilities": dict(answer.get("probabilities") or {}) or None,
                        "confidence": answer.get("confidence"),
                    }
                else:
                    letter = str(answer["choice"])
                    winner = dict(item.options).get(letter)
                    if winner is None:
                        continue
                    value = winner
                    extra = {
                        "probabilities": dict(answer.get("probabilities") or {}) or None,
                        "confidence": answer.get("confidence"),
                    }
            except (KeyError, TypeError, ValueError):
                continue
            for subject in item.subjects:
                rows.append((subject, _row(packet, item, subject, value=value, **extra)))
        return rows


def _score_value(score: Any, levels: Sequence[str]) -> float:
    """A ``score`` answer as a level index: a number as given (JEV), or a level's own name.

    Gemini Decision 1 answers a score question with a ``legend`` beside the score; whether the
    score is the index or the level text is not yet measured on a live grade reply, so both read
    the same. Anything else raises ValueError, and the item gets no row."""
    if isinstance(score, str) and score in levels:
        return float(list(levels).index(score))
    if isinstance(score, bool):
        raise ValueError("boolean score")
    return float(score)


class DecisionBackend(JevBackend):
    """The anchor on Gemini Decision 1 (review/58 WP9; review/49 "Gemini Decision 1 as the anchor").

    The same questions and parser as JEV; the packet is sized for this route's TPM-bound ceiling,
    and the output reservation is one token, the endpoint's whole output (it takes no max_tokens).
    """

    output_reservation = 1
    hard_input_ceiling = DECISION_HARD_INPUT_CEILING
    route_id = DECISION_ROUTE_ID

    def use_token_counts(self, model: str, *, token_limit: int | None = None) -> None:
        """Keep chars/4: Google admits a Decision request on characters, not on real tokens."""


class DeciderBackend(JevBackend):
    """The second anchor on Perplexity Decider V1.3 (review/58 12.9): JEV's questions and parser.

    OpenRouter's decision reply has Gemini Decision 1's shape (noul probabilities; choice with
    ``probabilities`` and ``confidence``; score), so the parser is unchanged."""

    output_reservation = 1
    hard_input_ceiling = DECIDER_HARD_INPUT_CEILING
    route_id = DECIDER_ROUTE_ID

    def parse(self, packet: Packet, output: Any) -> list[tuple[Subject, dict[str, Any]]]:
        """As a sibling, a yes/no reading is stored as a vote, like a chat sibling's.

        Agreement and contested checks compare a sibling's verdict, not a probability. The raw
        probability stays on the row, so a later threshold can be applied to stored answers."""
        rows = super().parse(packet, output)
        if packet.role != "sibling":
            return rows
        for subject, row in rows:
            if row["kind"] in ("validate", "gate"):
                tag = subject.task == "tag" and row["kind"] == "validate"
                threshold = DECIDER_SIBLING_TAG_THRESHOLD if tag else 0.5
                row["probability"] = row["value"]
                row["value"] = row["value"] >= threshold
        return rows


# Models that answer typed questions and can sit in the sibling lane beside chat judges. Karpo
# answers the same questions but only as an anchor (KarpoBackend.build); see review/58 for what
# adding it as a sibling would take.
DECISION_SIBLING_MODELS = frozenset({DECIDER_MODEL})


# The questions a Karpo packet may hold, with each one's typed shape, all on a T1 passage: yes/no
# (``noul``) questions, and the moment attention grade (``score``). The worker binds the same map.
KARPO_QUESTIONS = {
    ("tag", "supported"): "noul",
    ("moment", "supported"): "noul",
    ("moment", "publishable"): "noul",
    ("moment", "usefulness"): "score",
}


class KarpoBackend(JevBackend):
    """Explicitly routed T1 yes/no and grade packets for the deferred Karpo worker."""

    max_items = 32
    output_reservation = 1
    hard_input_ceiling = 64_000

    def build(self, packet: Packet) -> InferenceJob:
        from citypods.judging.decision_batch import build_items

        if (
            packet.purpose != "judge:anchor"
            or packet.role != "anchor"
            or packet.judge_model not in ("karpo-9b-fp8", "karpo-12b-fp8")
            or not 1 <= len(packet.items) <= self.max_items
        ):
            raise ValueError("invalid Karpo anchor packet")
        rows = {}
        for item in packet.items:
            if item.qid in rows:
                raise ValueError("duplicate Karpo question ID")
            row = build_items([item])[0]
            if (
                KARPO_QUESTIONS.get((row["task"], row["question_id"])) != row["question"]["type"]
                or row["tier"] != "T1"
            ):
                raise ValueError("Karpo accepts only its listed T1 questions")
            rows[item.qid] = row
        job = super().build(packet)
        route_id = {
            "karpo-9b-fp8": "cloud_run_karpo_9b_fp8",
            "karpo-12b-fp8": "cloud_run_karpo_12b_fp8",
        }[packet.judge_model]
        job.inputs["llm_policy"] = replace(job.inputs["llm_policy"], allowed_route_ids=(route_id,))
        job.inputs["karpo"] = {"schema_version": 1, "rows_by_qid": rows}
        packet_bytes = json.dumps(
            {"systemone": job.inputs["systemone"], "karpo": job.inputs["karpo"]},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        if len(packet_bytes) > 256 * 1024:
            raise ValueError("Karpo packet exceeds 256 KiB")
        return job


# The anchor backend for each anchor model the judge lane may name.
ANCHOR_BACKENDS: dict[str, type[JevBackend]] = {
    JEV_MODEL: JevBackend,
    DECISION_MODEL: DecisionBackend,
    DECIDER_MODEL: DeciderBackend,
    "karpo-9b-fp8": KarpoBackend,
    "karpo-12b-fp8": KarpoBackend,
}


def anchor_backend_class(model: str) -> type[JevBackend]:
    """The backend for an anchor model; an unknown model is a configuration error."""
    try:
        return ANCHOR_BACKENDS[model]
    except KeyError:
        raise ValueError(f"no anchor backend for judge model {model!r}") from None


ANSWER_FIELD = {"validate": "verdict", "gate": "verdict", "grade": "level", "choose": "choice"}


# How a chat judge is told to lay out its reply; matches ``_array_schema``.
ARRAY_REPLY = (
    "Return one JSON object with three arrays: checks, grades and picks. Put each item exactly "
    "once in the array its answer_with names (verdict in checks, level in grades, choice in "
    "picks), with id, reason and that field; leave an array empty when no item belongs in it. "
)


def _list_minimums(items: Sequence[Item]) -> dict[str, int]:
    """Entries each reply list must hold: the items answered in it.

    Without this Nemotron often left out every gate question and stopped (review/78 section 9.2).
    """
    return {
        name: sum(ANSWER_FIELD[item.question.kind] == field for item in items)
        for field, name in ANSWER_ARRAYS.items()
    }


class ChatJudgeBackend:
    role = "sibling"

    def __init__(
        self,
        *,
        max_total_tokens: int,
        max_items: int,
        output_reservation: int = CHAT_JUDGE_OUTPUT_RESERVATION,
        allow_single_item_overflow: bool = False,
        overflow_input_limit: int | None = None,
    ):
        self.max_total_tokens = max_total_tokens
        self.max_question_tokens = max_total_tokens
        self.max_items = max_items
        self.output_reservation = output_reservation
        self.allow_single_item_overflow = allow_single_item_overflow
        self.overflow_input_limit = overflow_input_limit
        # The model whose own tokenizer sizes packets, once ``use_token_counts`` finds one.
        self.counting_model: str | None = None

    def use_token_counts(self, model: str) -> None:
        """Size packets by ``model``'s real token count instead of chars/4.

        Without a tokenizer for the model nothing changes; the chars/4 estimate stays the
        fallback. The count includes the resolved structured-output contract.
        """
        ensure_contract()
        from citypods.compute.llm import contract_payload
        from citypods.compute.token_count import count_input_tokens

        if (
            count_input_tokens(
                model,
                self._messages(()),
                contract_payload(JUDGE_REQUEST_CONTRACT),
                include_offset=True,
            )
            is not None
        ):
            self.counting_model = model

    SYSTEM = (
        "You are an independent judge. Answer every item using only the evidence given with it. "
        "Never rewrite or create a candidate. "
        + ARRAY_REPLY
        + "Never omit the required field or put its value only in reason. "
        "For each item return its id and exactly the field "
        "its kind asks for: validate -> verdict (true if supported); gate -> verdict (true if it "
        "must be held back); grade -> level (0 = lowest listed level); choose -> choice (the "
        "option letter). Fill only the field named in the item's answer_with; for choose, "
        "choice must be exactly one of the item's options. Always give a reason (at most 300 "
        "characters): start reason with at least five consecutive words copied exactly from "
        "the evidence, then briefly explain if needed. Do not surround the copied passage or "
        "paraphrases with quotation marks. Include the passage even when nothing is flagged; "
        "Quote quality is checked separately from the required decision."
    )

    def _messages(self, packet_items: Sequence[Item]) -> list[dict[str, str]]:
        items = []
        for number, item in enumerate(packet_items, start=1):
            entry: dict[str, Any] = {
                "id": f"q{number}",
                "kind": item.question.kind,
                # The one field this item is answered in. Left to the system prompt alone, Gemma
                # wrote the option letter inside `reason` and left `choice` null on every choose
                # item (265 of 265, 2026-10-13/14), so no choose answer was ever recorded.
                "answer_with": ANSWER_FIELD[item.question.kind],
                "item": item.text(),
            }
            if item.question.kind == "grade":
                # Numbered: unnumbered, models answered 4 on a scale of 0 to 3.
                entry["levels"] = [f"{n}: {text}" for n, text in enumerate(item.question.levels)]
            if item.question.kind == "choose":
                entry["options"] = [letter for letter, _value in item.options]
            items.append(entry)
        return [
            {"role": "system", "content": self.SYSTEM},
            {"role": "user", "content": json.dumps({"items": items}, ensure_ascii=False)},
        ]

    def packet_input_estimate(self, items: Sequence[Item]) -> int:
        """Use enqueue's complete-request estimate, including the resolved structured contract.

        With a tokenizer configured by ``use_token_counts`` this is the model's real token count
        (including any learned offset); otherwise it is the same chars/4 estimate enqueue sends.
        """
        ensure_contract()
        from citypods.compute.llm import contract_payload, structured_output_tokens, with_min_items

        contract = contract_payload(JUDGE_REQUEST_CONTRACT)
        contract["schema"] = with_min_items(contract["schema"], _list_minimums(items))
        if self.counting_model:
            from citypods.compute.token_count import count_input_tokens

            counted = count_input_tokens(
                self.counting_model,
                self._messages(items),
                contract,
                include_offset=True,
            )
            if counted is not None:
                return counted
        return estimate_message_tokens(self._messages(items)) + structured_output_tokens(contract)

    def build(self, packet: Packet) -> InferenceJob:
        ensure_contract()
        return InferenceJob(
            task="judge",
            inputs={
                "messages": self._messages(packet.items),
                "structured_output": JUDGE_REQUEST_CONTRACT,
                "schema_min_items": _list_minimums(packet.items),
                "llm_policy": _policy(packet.purpose, packet.judge_model),
                "packet": {
                    "items": len(packet.items),
                    "splittable": len(packet.items) > 1,
                    **({"rung": packet.rung} if packet.rung else {}),
                },
                "max_tokens": self.output_reservation,
                "max_tokens_mode": "route_max",
            },
            recipe_hash=packet.recipe_hash,
        )

    def parse(self, packet: Packet, output: Any) -> list[tuple[Subject, dict[str, Any]]]:
        try:
            ensure_contract()
            from citypods.compute.structured import response_model

            raw = parse_chat_response(output)
            # Typed replies must satisfy their per-kind contract. Only older replies without
            # kind use the legacy parser; malformed v3 answers cannot downgrade to v1.
            contract = response_model(reply_contract(raw))
            reply = contract.model_validate(raw)
        except (AttributeError, KeyError, IndexError, TypeError, ValueError):
            return []
        by_id: dict[str, list[Any]] = {}
        for answer in reply.answers:
            by_id.setdefault(answer.id, []).append(answer)
        rows: list[tuple[Subject, dict[str, Any]]] = []
        for item in packet.items:
            # By number; else by qid, as requests before revision 6 named items.
            found = by_id.get(packet.ref(item)) or by_id.get(item.qid)
            # Of an id answered in two lists, only the list its question asks for counts.
            field_name = ANSWER_FIELD[item.question.kind]
            answer = next(
                (a for a in found or () if getattr(a, field_name, None) is not None),
                None,
            )
            if answer is None and not found:
                answer = _shortened_answer(reply.answers, packet, item)
            if answer is None:
                continue
            kind = item.question.kind
            if getattr(answer, "kind", kind) != kind:
                continue
            if kind in ("validate", "gate"):
                if answer.verdict is None:
                    continue
                value: Any = bool(answer.verdict)
            elif kind == "grade":
                if answer.level is None or answer.level >= len(item.question.levels):
                    continue
                value = int(answer.level)
            else:
                value = dict(item.options).get(str(answer.choice or ""))
                if value is None:
                    continue
            for subject in item.subjects:
                rows.append(
                    (
                        subject,
                        _row(packet, item, subject, value=value, reason=answer.reason or None),
                    )
                )
        return rows


def _shortens(reply_id: str, qid: str) -> bool:
    """Whether ``reply_id`` is ``qid`` cut short: at least its whole subject, ``subj-`` optional."""
    full = qid.removeprefix("subj-")
    short = reply_id.removeprefix("subj-")
    return len(short) >= len(full.split(":", 1)[0]) and full.startswith(short)


def _shortened_answer(answers: Sequence[Any], packet: Packet, item: Item) -> Any:
    """The answer whose shortened id can mean only ``item``, or ``None``.

    For requests that named items by qid: Nemotron answered with the subject id alone. Only one
    question of the request with the same value field may fit, and repeats must agree.
    """
    peers = item.asked_peers
    if not item.asked_qid:
        peers = tuple((peer.qid, peer.question.kind) for peer in packet.items)
    field_name = ANSWER_FIELD[item.question.kind]
    asked = {qid for qid, _ in peers}
    rivals = [qid for qid, kind in peers if ANSWER_FIELD[kind] == field_name]
    hits = [
        answer
        for answer in answers
        if answer.id not in asked
        and getattr(answer, field_name, None) is not None
        and [qid for qid in rivals if _shortens(answer.id, qid)] == [item.qid]
    ]
    return hits[0] if len({getattr(answer, field_name) for answer in hits}) == 1 else None


class AdjudicatorBackend(ChatJudgeBackend):
    """The third judge, asked only about contested items and a calibration sample (PR5).

    It is told to try to disprove the claim, so it cannot simply defer to the earlier answers, and
    it is never shown them: a contested item and a sampled one read the same, which keeps the
    adjudicator's agreement with the judges measurable where they agreed."""

    role = "adjudicator"

    SYSTEM = (
        "You are the adjudicator. Decide every item using only the evidence given with it. Try to "
        "disprove the claim being tested: answer that it is supported only if the evidence leaves "
        "no reasonable way to read it otherwise. Never rewrite or create a candidate. "
        + ARRAY_REPLY
        + "Never omit the required field or put its value only in reason. For each "
        "item return its id and exactly the field its kind asks for: validate -> verdict (true if "
        "supported); gate -> verdict (true if it must be held back); grade -> level (0 = lowest "
        "listed level); choose -> choice (the option letter). Fill only the field named in the "
        "item's answer_with; for choose, choice must be exactly one of the item's options. "
        "Always give a reason (at most 300 characters): start reason with at least five "
        "consecutive words copied exactly from the evidence that decide the item, then briefly "
        "explain if needed. Do not surround the copied passage or paraphrases with quotation "
        "marks. Include the passage even when nothing is flagged; a reason without a real "
        "copied passage is discarded."
    )


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def choose_options(subjects: Sequence[Subject], *, reverse: bool) -> tuple[tuple[str, str], ...]:
    ordered = sorted(s.subject_id for s in subjects)
    if reverse:
        ordered.reverse()
    return tuple(zip(CHOICE_LETTERS, ordered, strict=False))
