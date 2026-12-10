# Provider chapter title eval (GH#2859, review/62)

Offline evaluation of agenda-grounded titles for **provider** chapters. Nothing here changes
production state, routes or pipeline versions. Design and results: [review/62](../../review/62-agenda-grounded-provider-chapter-titles.md).

| File | What it is |
|---|---|
| `set.json` | Frozen, stratified sample of `evals/chapter-agenda` **main**-set provider chapters (193), split **by meeting** into `dev` (128) and `test` (65). Issue/pilot examples are pinned to dev. The chapter-agenda holdout is not used. |
| `spans.json` | Gold agenda anchor per chapter: `method: auto` (deterministic locator) or `method: agent` (labeled by the agent from the agenda text; **not** human labels). `status: absent` means the correct behavior is to abstain. Test-split anchors are added only after the design is frozen. |
| `backup.json` | First per-chapter backup document by **production's own** `AgendaTextStage` (re-run against capture storage). Result: no real document is attributed to any main-set chapter (Granicus links are MediaPlayer video-index pages). |
| `supplement.json`, `backup-supplement.json` | **Exploratory** set: 30 chapters from 6 recent Denton County Commissioners Court meetings (a feed in neither chapter-agenda split), with first backup documents attributed by **harness-only manifest order** (not production). Split 20 dev / 10 test by meeting. Used for variants (c) and (e). |
| `transcript-set.json` | Transcript-tier sample (review/62 §14.32); excerpts are not committed. `scripts/eval_chapter_title_transcript.py` freezes, runs and reports it; results are `results/transcript-*.json`. |
| `results/` | One file per variant × model: raw replies kept so validators can re-score without new calls. |
| `rounds/<name>/items.json` | The blind ranking payload seeded into the ranking artifact's database. |
| `rounds/<name>/key.json` | Candidate key → variant/model cells. **Do not open while ranking.** |
| `ranking/index.html` | The ranking page (published as a private claude.ai artifact). |

## Variants

- **a** — reuse a stored whole-agenda extraction (`evals/chapter-agenda/results/`) + the crosswalk matcher; no added calls.
- **b** — one call per chapter: an agenda window chosen from the provider title alone, plus neighbor chapter titles.
- **c** — (b) plus the first backup document (supplement set only).
- **d** — one call per meeting with the full numbered agenda and all set chapters of that meeting.
- **e** — (d) plus each chapter's first backup document where one exists (supplement meetings only).

Every call returns `short_title` (≤35 in `titles-v1`; ≤40 and ≤5 words in `titles-v2`) and
`standard_title` (≤65) together, plus the matched lines and a verbatim evidence quote. The short
title is what podcast apps show (ID3, the identical JSON sidecar and description timestamps; at most
45 characters); the standard title is for the website and meeting page (review/62 §14.1).

## Commands

```bash
python scripts/eval_chapter_titles.py spans --split dev
python scripts/eval_chapter_titles.py reuse --results evals/chapter-agenda/results/2026-11-15-nemotron-reasoning.json --label "nvidia/nemotron-3-ultra-550b-a55b:free (reasoning off)"
PYTHONPATH=$PWD /usr/local/bin/citypods-env python scripts/eval_chapter_titles.py run --variant b --model openai/gpt-oss-120b --workers 1
PYTHONPATH=$PWD /usr/local/bin/citypods-env python scripts/eval_chapter_titles.py run --variant d --model z-ai/glm-5.3-flash --request-param 'reasoning_effort="low"'
python scripts/eval_chapter_titles.py score evals/chapter-titles/results/*.json
python scripts/eval_chapter_titles.py export-round --name r1 evals/chapter-titles/results/*.json
python scripts/eval_chapter_titles.py compose-chain evals/chapter-titles/results/d-particle-ai-particle-1.json ...
PYTHONPATH=$PWD /usr/local/bin/citypods-env python scripts/eval_chapter_titles.py chain --split test --tag refreeze
# Short-title round (r3): candidates merged and shown on the short title only
python scripts/eval_chapter_titles.py export-round --name r3 --judge short --slots 3 RUN.json ...
# Window tier vs v2c (r4, review/62 §14.13): GLM v2c (d), GLM window and Nemotron window, short titles
python scripts/eval_chapter_titles.py export-round --name r4 --judge short --slots 3 evals/chapter-titles/results/orcarouter-d-zai-glm-5-3-flash-titles-v2c.json evals/chapter-titles/results/orcarouter-w-zai-glm-5-3-flash-window-v1.json evals/chapter-titles/results/w-openrouter-nvidia-nemotron-3-5-super-vl-free-window-v1.json
# Prompt comparison (dev only): --prompt picks a SYSTEM_PROMPTS / DRAFT_PROMPTS key, --tag prefixes
# the checkpoint and result file so a repeat of the same prompt does not overwrite the first run.
PYTHONPATH=$PWD /usr/local/bin/citypods-env python scripts/eval_chapter_titles.py run --variant d --model openrouter/nvidia/nemotron-3.5-super-vl:free --prompt titles-v2
PYTHONPATH=$PWD /usr/local/bin/citypods-env python scripts/eval_chapter_titles.py run --variant d --model openrouter/nvidia/nemotron-3.5-super-vl:free --tag repeat
# GLM on the free OrcaRouter route with low reasoning (the frozen chain's first stage); rerun the same
# command to retry calls a free-tier rate limit failed (answered calls are checkpointed)
PYTHONPATH=$PWD /usr/local/bin/citypods-env python scripts/eval_chapter_titles.py run --variant d --model zai/glm-5.3-flash --route orcarouter_zai_glm_5_3_flash_free --request-param reasoning_effort='"low"' --prompt titles-v2c --tag orcarouter-
# Item-window tier (review/62 §14.13): deterministic window per chapter, title-only prompt
PYTHONPATH=$PWD /usr/local/bin/citypods-env python scripts/eval_chapter_titles.py run --variant w --model zai/glm-5.3-flash --route orcarouter_zai_glm_5_3_flash_free --request-param reasoning_effort='"low"' --prompt window-v1 --tag orcarouter-
# Other models on the window prompt (review/62 §14.16), e.g. MiniMax M3.1 flash on its NVIDIA route
PYTHONPATH=$PWD /usr/local/bin/citypods-env python scripts/eval_chapter_titles.py run --variant w --model minimaxai/minimax-m3.1-flash --prompt window-v1 --workers 1
# Several meetings per call (review/62 §14.21): whole meetings packed up to N chapters
PYTHONPATH=$PWD /usr/local/bin/citypods-env python scripts/eval_chapter_titles.py run --variant w --model zai/glm-5.3-flash --route orcarouter_zai_glm_5_3_flash_free --request-param reasoning_effort='"low"' --prompt window-v1 --tag bundle30-n-orcarouter- --bundle-chapters 30 --split test
# The window-first lane chain (review/62 §14.15)
python scripts/eval_chapter_titles.py rubric-chain GLM-W.json NEMOTRON-W.json
# The four-tier chain (a meeting-level abstention goes straight to the window tier)
python scripts/eval_chapter_titles.py rubric-chain GLM-D.json NEMOTRON-D.json GLM-W.json NEMOTRON-W.json
# Absolute rubric (review/62 §14.2), no calls:
python scripts/eval_chapter_titles.py rubric --surface app evals/chapter-titles/results/d-*.json
python scripts/eval_chapter_titles.py rubric-chain FIRST.json SECOND.json
python scripts/eval_chapter_titles.py rubric-round --surface page r1 r2
```

`rubric` scores the title that would be served on one surface (`app`, the primary one: short, ≤45
characters, more than five words only a soft flag; `page`: standard, ≤75), 0–5, from `citypods/chapter_title_rubric.py`. `rubric-chain`
composes a chain with production's run-time checks, including the locator cross-check.
`score-round` also reports `head_to_head_by_difference`: wins split into cosmetic (same words after
case and punctuation), minor (word sets overlap at least 60%) and substantive differences, since
an order between near-identical titles is mostly taste (review/62 §14.14).
`rubric-round` measures how often the rubric agrees with a ranking round's order. The consolidated
`titles-v2` comparison is `results/titles-v2-summary.json`.

## Frozen design

`DESIGN_FROZEN` records it (review/62 §12): variant d, with `FROZEN_CHAIN` as the model order,
Particle 1, then Nemotron 3.5 Super VL (thinking off), then GLM 5.3 flash (low reasoning).

A chapter whose answer fails a run-time check (`runtime_failures`) is sent to the next model,
which is asked only for the failed chapters of that meeting. The provider title is kept only
after every model has failed the chapter. Wrong item needs the gold anchor, so it is scored but
never triggers the fallback.

`compose-chain` estimates the chain from full run files without calls. `chain` runs it for real
and writes `results/<tag>-d-<split>.json` (`--tag`, default `chain`).

`--route ROUTE_ID` puts that route first and `--request-param KEY=JSON` (repeatable) merges into
its request body, both in process only; the result file records them as `route_override`.

`run --split test` refuses until `DESIGN_FROZEN` exists in this folder (the sealed split).

## Mechanical validation

Hard failures (a candidate with any is never shown for ranking): unknown `match`, empty title,
clipped ending or unbalanced parenthesis, evidence quote not verbatim in the cited lines
(`chapter_titles._evidence_span`, ±4-line drift), an outcome word (approved, passed, adopted, ...)
not present in the evidence, and a wrong item against the gold anchor (including a span that runs
into a sibling item, 3B → 3C). Soft flags: overlong (short > 45, standard > 75), unexplained
acronyms, unchanged provider title. Route failures (provider/transport errors after retries) are
counted separately and never scored as quality.
