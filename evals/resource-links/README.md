# resource-links evaluation set (review/64 §10, GH#2250)

Scores the deterministic **Tier 0** resolver (`citypods/resource_links.py`) offline: no network, no
LLM. The set decides whether Tier 0 is useful and, later, whether a Tier 1 LLM lane is worth
building (review/64 §12 item 6).

## Status: gold is pending human labels

`gold.json` / `holdout/gold.json` do **not exist yet**. No precision or recall is claimed anywhere.
`scripts/eval_resource_links.py --split main|holdout` reports `pending human labels` plus raw counts
(units, candidates, rendered links by resolver, ungrounded drops, privacy-screen leaks).

To produce gold: a maintainer fills `human_verdict` (`correct` | `wrong` | `not_a_resource` |
`private`) and optionally `human_target_url` in `labeling-sheet.csv`, then runs
`python scripts/eval_resource_links.py --gold-from-sheet evals/resource-links/labeling-sheet.csv`.
Gold is human only; never label from model output. A split with any unlabeled rendered link stays
`pending human labels`.

## Provenance and selection (version 1)

`manifest.json` (main, 29 meetings) and `holdout/manifest.json` (24 meetings) are the agenda text
of the committed `evals/chapter-agenda` sets, which are already meeting-disjoint. No transcript
state exists offline, so v1 units are **written agenda text, not spoken transcript**; line index
stands in for time. Version 1 therefore measures resolver behaviour on real citations (statutes,
resolutions) and negatives (meetings with no cue: 17 main, 21 holdout), not spoken-mention recall.
A transcript freeze (council + P&Z, >=40 main / >=20 holdout, >=10 negatives, stratified by provider
and length, per review/64 §10) is a later reviewed version bump of this directory.

Known limits: three providers, mostly short agendas, no attachments recorded (so the agenda-packet
and numbered-instrument resolvers have nothing to match yet), and the dominant statute family is
Open Meetings §551.07x closed-session boilerplate, which the denylist rejects by design.

## Holdout rule

Nobody inspects holdout outputs while tuning. A resolver change is accepted only if it does not hurt
holdout.

## Pass bar (proposed; maintainer sets it before enabling)

- `wrong_rendered == 0` and `privacy_leaks == 0` on **both** splits (omission is harmless).
- `link_precision >= 0.98` over rendered links.
- `link_recall >= 0.5` of gold-resolvable statute/packet mentions (deliberately low; it only proves
  the feature is not inert).

Results are written to `results/<date>.json` and `results/<date>-holdout.json`.
`evals/coverage.yml` is untouched: there is no LLM lane until review/64 PR 7.
