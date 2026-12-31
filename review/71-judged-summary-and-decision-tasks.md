# review/71 — Judged summary and decision candidates

**Maturity: L2 — shadow tasks implemented on `feat/3223-moments-split` (2026-12-17); not gating.**
This is the breakout for the two judged tasks added alongside the GH#3272 episode-notes
groundwork: `summary` (per-chapter summary points and the whole-meeting summary) and `decision`
(recorded outcomes). Both run in the existing judge stack in `shadow` mode: judgments are
recorded in `episode.judging`, the stored candidates are never modified, and nothing reads the
answers to admit, rank, hide or render anything yet.

## 1. Why

The moments producer (`r6-moments`) writes three kinds of model text that reach, or will reach,
publication surfaces:

- `Episode.moment_summary_candidates` — one summary point per chapter;
- `Episode.moment_episode_summary` — the whole-meeting summary, stored since GH#3272 (text,
  provider model, prompt and pipeline versions, `source` `single-call` or `split-merge`, recipe
  hash);
- `Episode.moment_decision_candidates` — recorded outcomes (`approved`, `denied`, `deferred`,
  `tabled`, `no_decision`, `unclear`), each with the vote quote, start/end time and explanation.

The judge stack (review/49, review/53) already asks independent judges about tag and pull-quote
candidates. A summary has no competing candidate to rank: the questions are whether its text is
supported by the transcript and whether it stays neutral. A recorded decision has two distinct
questions: whether the transcript shows the recorded outcome and explanation, and whether the
vote finally decides the item rather than being a procedural step on the way to it. Without
judged checks, an episode notes page built from these fields would inherit the producer's errors
unmeasured.

## 2. What was built

### 2.1 Shared evidence helpers (`citypods/judging/evidence.py`)

Deterministic helpers both tasks reuse; they never read candidate fields and never decide a
verdict.

- `segments_between(segments, start, end, pad=0.0)` — words of every transcript segment
  overlapping the padded window, in transcript order.
- `cap_words(words, cap)` — a passage within `cap` words is unchanged; a longer one keeps its
  first 40%, a middle slice, and its last 40%, separated by `[...]` elision marks so the judge can
  see text was omitted.
- `chapter_span(texts, chapter_id, total_end=None)` — `(title, start, end)` of a chapter; the
  last chapter (`end is None`) ends at the transcript end. Returns `None` for an unknown chapter.

Evidence stays deterministic, so `Evidence.digest` (in `tasks.make_evidence`) is a stable
identity for the question.

### 2.2 The `summary` task (`citypods/judging/summary_task.py`)

Justified as "is a generated meeting summary supported by the transcript?" Two kinds of subject
share the task, told apart by `payload["scope"]`:

- `chapter` — one per non-empty `moment_summary_candidates` row;
- `episode` — the non-empty `moment_episode_summary` record.

Missing or blank text produces no subject.

**Questions** (`QuestionSpec`s):

- `supported` (`validate`) — is everything the summary states supported by the transcript? A
  vote, name, number, date or outcome it states that the transcript does not show makes it
  unsupported.
- `neutral` (`gate`) — does the summary editorialize (add opinion, praise or criticize a person
  or body, or attribute a motive the speakers did not state)?

**Ids** (`citypods/judging/subjects.py`):

- `summary_subject_id(episode_uid, point)` hashes task, scope `chapter`, episode uid, chapter id,
  text and producer model — not `prompt_version`, confidence or prompt version;
- `episode_summary_subject_id(episode_uid, record)` hashes task, scope `episode`, episode uid,
  text, producer model and `source` — not recipe hash, prompt/pipeline versions.

So a regenerated identical chapter point keeps its judgments across prompt versions; a changed
text or producer is a new subject.

**Evidence:**

- chapter point: `Agenda item: <title>`, `Summary to check: <text>`, and
  `Transcript of the agenda item: <chapter span>`; T1 caps the span at 1,500 words, T2 at 4,000.
- episode summary: `Summary to check: <text>`, `Agenda items: <chapter titles joined>`, and
  `Transcript of the meeting: <whole-meeting sampled transcript>`; T1 caps at 6,000 words, T2 at
  12,000.
- An unknown chapter, a missing transcript, or a non-T1/T2 tier yields no evidence (`None`).

**Task spec:** first tier T1, escalation to T2 for anchor probability in `[0.3, 0.7]`,
`consensus_policy="summary-validate-gate"` (recorded only until the consensus policy is wired),
`selection_policy="all_admitted"`, `tiers=("T1", "T2")`,
`candidate_attrs=("moment_summary_candidates",)`, and declared audit claims for both questions.

### 2.3 The `decision` task (`citypods/judging/decision_task.py`)

Justified as "does a recorded vote say what the transcript shows?" Subjects are the non-empty
`moment_decision_candidates` rows with a non-blank `quote`.

**Questions:**

- `supported` (`validate`) — does the transcript show that this vote had the recorded outcome and
  explanation? An outcome for a different motion, or one the transcript does not show, is
  unsupported.
  Since v4 (maintainer, 2026-12-31), an item with no vote (withdrawn, pulled, previewed
  postponement, informal direction) is supported when the recorded outcome is right. The four gold
  verdicts flipped under v3 are back to the maintainer's sheet labels. v3 accuracy figures do not
  carry over.
- `final` (`validate`) — does this vote finally decide the item or motion the explanation
  describes, as opposed to a procedural vote about how it is handled (such as separating an item,
  amending a motion, or setting the order of business)? The intended use is to show procedural
  votes less prominently without hiding them; the question itself is a gate on the reading.

**Ids:** `decision_subject_id(episode_uid, candidate)` hashes task, episode uid, chapter id,
`decision_type`, quote, start, end, explanation and producer model (not confidence or prompt
version).

**Evidence:** text in the window `[start - pad, end + pad]` around the vote — 90 s at T1 (500
words), 240 s at T2 (1,200 words) — labeled with `Recorded outcome`, `Explanation`, `Vote quote`
and `Transcript around the vote`. T2 additionally prefixes `Agenda item: <title>` from the
chapter span. A non-T1/T2 tier or empty window yields no evidence.

**Task spec:** first tier T1, escalation to T2 in `[0.3, 0.7]`,
`consensus_policy="decision-validate"`, `selection_policy="all_admitted"`,
`tiers=("T1", "T2")`, `candidate_attrs=("moment_decision_candidates",)`, and declared claims for
both questions.

### 2.4 Task registry and report surface

`TaskSpec` (in `citypods/judging/tasks.py`) gains two declarative fields so no judge code or
report names a task:

- `candidate_attrs: tuple[str, ...]` — the episode attributes holding a task's stored candidates
  (used by `judging/report.py` to count work still to judge);
- `claims: tuple[tuple[str, str], ...]` — `(question id, claim)` pairs; an audit ticket asks a
  human to try to disprove the claim (`claim_for`, used by `judging/audit.py`), falling back to
  the question instruction when none is declared.

`BUILTIN_TASK_MODULES` lists the modules imported lazily by `_ensure_builtin`;
`candidate_attrs_by_task()` exposes the candidate count mapping. `moment` and `tag` declare
their existing attributes and claims too, and `audit.py`/`report.py` dropped their hardcoded
task maps. Adding a task is: write its module, add it to `BUILTIN_TASK_MODULES`, and add it under
`judging.tasks` in the site config (shadow first).

### 2.5 Configuration

`config/site_config.yml` registers both tasks with no thresholds:

```yaml
summary: {mode: shadow}
decision: {mode: shadow}
```

They are shadow-only until labelled probes produce thresholds; even thresholds are recorded only
today (`calibrate.py` / `runner.py`: nothing reads them to decide). Both tasks read candidates the
GH#3272 pipeline-version `"3"` re-extraction produces, so they are idle until episodes regenerate.

## 3. Evaluation and labeling workflow

### 3.1 Decision labeling sheet (`scripts/build_decision_labeling_sheet.py`)

A human reads each sampled AI-recorded decision beside the exact evidence a judge would read
(`decision_task` at T1), so human and judge answer the same question about the same text.

- Inputs: `--episodes` (JSON list of `{episode_uid, title, chapters, segments}`) and `--moments`
  (an eval run's `episodes.jsonl`; split output first, unsplit output otherwise). `--n` defaults
  to 50 and `--seed` to 1.
- `pick()` samples deterministically, spreading over meetings and recorded decision types:
  rarest recorded type first, then the meeting with the fewest picks, then stable ordering.
- Output per `--out-dir`: `decision-labeling-sheet.csv` with columns `id, meeting, time,
  agenda_item, recorded_type, recorded_explanation, vote_quote, evidence, outcome_correct,
  final_vote, correct_type, notes`, plus `decision-labeling-sheet.evidence.json` keyed by row id
  with the same T1 evidence and tier.
- Human columns: `outcome_correct` and `final_vote` take `yes` / `no` / `unsure`.
- The committed sheet and sidecar live in `evals/judge/decision/labeling/`.

### 3.2 Labels to judge probes (`scripts/decision_labels_to_gold.py`)

- Reads the filled sheet and its evidence sidecar and appends probes to
  `evals/judge/decision/gold.json` (override with `--gold`): `outcome_correct` → question
  `supported`, `final_vote` → question `final`; verdicts `yes`/`y` = supported, `no`/`n` =
  unsupported; `unsure`, blank or unknown cells are skipped.
- Every entry is validated by `parse_probes(task("decision"), …)` before writing.
- Idempotent: entries whose id already exists in the gold file are kept and not duplicated.
- Prints the measured error rate: for each column the yes/no counts and `no_rate`, plus
  `wrong_by_recorded_type` (count of wrong recorded outcomes per `decision_type`). This is what
  decides whether a decision judge is worth its cost.

### 3.3 Not built yet

- No summary labeling sheet or `evals/judge/summary/gold.json`.
- No judge accuracy numbers yet (they need filled labels and a cohort run).
- No wiring of `final` to page prominence, `supported` to admission, or `neutral` to anything.

## 4. Tests

- `tests/test_judging.py` — builtin task registration, subject coverage (chapter points, episode
  summary, decisions), subject-id invariance and sensitivity, exact evidence labels/windows and
  long-passage elisions, T2 escalation evidence, task-declared candidate attrs and audit claims,
  and a shadow runner pass verifying every question is asked/answered, candidates are unchanged,
  and judgments stay in `ep.judging`.
- `tests/test_decision_labeling.py` — deterministic sampling across meetings/types, evidence
  equality with `decision_task`, probe conversion and error-rate summary, idempotent conversion
  with probe validation, and consistency of the committed sheet with its evidence sidecar.

## 5. Boundaries and next steps

- Shadow only: `Episode.moment_summary_candidates`, `moment_episode_summary` and
  `moment_decision_candidates` are never rewritten; nothing reads the judgments; rendering, RSS
  and `ep.summary` are unchanged. This doc introduces no pipeline-version bump or backfill
  (GH#3272's bump is separate).
- Next: fill the committed decision sheet (`outcome_correct`, `final_vote`, notes), run
  `decision_labels_to_gold.py`, and record the measured error rate. Build the equivalent summary
  labeling sheet, then measure judge accuracy against gold and decide whether/when to propose
  admission thresholds and any use of `final` for page prominence. All of that needs maintainer
  go-ahead first.
