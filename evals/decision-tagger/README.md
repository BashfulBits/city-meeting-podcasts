# Decision-Model Tagger & Pre-Filter Evaluation (#2675, #2705)

Offline, evaluation-only study of Perplexity Decider V1.3 Free
(`perplexity/pplx-decider-v1.3:free`) and Perplexity Decider Flash V1.3 Free
(`perplexity/pplx-decider-flash-v1.3:free`) on OpenRouter as a standalone topic tagger or
pre-filter for CityPods' 38-tag civic taxonomy. No production routes, configs, or Gemini Decision
quotas were touched.

## Provenance & Selection Method

- **Why `evals/open-weight-decision/`:** `evals/judge/tag/gold.json` is empty (`[]`) in the repo
  history, and `.citypods-state/` is empty locally. Per maintainer direction, inputs come from
  [`evals/open-weight-decision/`](../open-weight-decision/README.md) and
  [`config/taxonomy.yml`](../../config/taxonomy.yml) (v2, 38 tags).
- **Chapter selection (`freeze_inputs.py`):** 30 chapters stratified evenly across `dev` (15) and
  `holdout` (15) splits, prioritizing chapters with non-empty `gold.json["chapters"]` labels and
  sorted deterministically by `chapter_id`.
- **Operations tested (`run_eval.py`):**
  1. `POST /api/alpha/decisions`: 1 request per chapter with all 38 `noul` (yes/no) questions
     using the production `TAG_RUBRIC` and taxonomy label + description.
  2. `POST /api/alpha/extractions` (`locate` / span recovery): 1 request per chapter for all tags
     selected at `p >= 0.5`, using `type: "text"` fields asking for a verbatim supporting quote.
- **Caching & pacing:** Every response is cached atomically under `cache/<model>/<op>/<chapter_id>.json`
  at 3.2s pacing (~18.8 RPM, under OpenRouter's 20 RPM free-model limit).

## Known Limits

1. **Chapter gold is model-made, not human-audited:** `evals/open-weight-decision/gold.json["chapters"]`
   contains Claude-selected tags (`source: claude`) over the 12 `shown_tags` per chapter, not all
   38 tags. Agreement and over-selection across all 38 tags are measured against
   `production_reference.json["suggested_tags"]`.
2. **Baseline is pre-judge:** `suggested_tags` includes raw rule + LLM tagger candidates before
   judge filtering, which explains its `0.3645` precision at `0.7647` recall.
3. **Small sample per tag:** 30 chapters contain 51 positive gold tag instances across `shown_tags`;
   rare tags have `N = 0–3` and should not be threshold-tuned individually from this sample.
4. **Shared OpenRouter pool:** On this account, free models share a 1,000 RPD pool with
   production's `openrouter_pplx_decider_v1_3_free` anchor route (`review/58` §12.9).

## Headline Results (`results/summary.json`)

| Metric | Current Tagger (raw) | `pplx-decider-v1.3:free` | `pplx-decider-flash-v1.3:free` |
|---|---:|---:|---:|
| Completed chapters | 30 | 30 / 30 (HTTP 200) | 30 / 30 (HTTP 200) |
| Precision / Recall / F1 at `p >= 0.5` (12 shown) | 0.365 / 0.765 / 0.494 | **0.767** / 0.647 / 0.702 | 0.667 / **0.745** / **0.704** |
| Precision at equal recall (`R = 0.765`) | 0.365 | **0.650** (`p >= 0.33`) | 0.639 (`p >= 0.49`) |
| Mean selected tags / chapter (all 38, `p >= 0.5`) | 3.57 | 1.93 | 2.97 |
| Length correlation (`r`, chars vs selected) | — | 0.158 | 0.098 |
| Agreement with current tagger (Jaccard / kappa) | 1.000 / 1.000 | 0.295 / 0.332 | 0.292 / 0.331 |
| Mean input / output tokens per chapter | — | 7,158.3 / 38 | 7,158.3 / 38 |
| Mean latency per chapter (`decisions`) | — | 0.782 s | **0.300 s** |
| **Span recovery (`extractions` verbatim in transcript)** | — | **8.6% (5 / 58)** | **14.6% (13 / 89)** |
| **Meets >= 95% span-recovery gate (#2675)?** | — | **No** | **No** |

### Why Span Recovery Failed

OpenRouter `/api/alpha/decisions` accepts only `noul | choice | score | box` (not `locate`).
Perplexity Decider's span-localization capability lives on `/api/alpha/extractions` (`fields` with
`type: "text"`), which behaves as a short-entity extractive QA head rather than a topic-quote
finder: it returned `"value": null` for 53/58 (`v1.3`) and 75/89 (`flash-v1.3`) selected tags. `span: [start, end]` offsets matched `state[start:end]` 100% of the time (5/5 and 14/14, though
1 `flash-v1.3` match was in the chapter title rather than transcript text).

### Pre-Filter Variant (38 Tags -> Shortlist Before Chat Tagger)

| Shortlist Rule | `v1.3` Size (% of 38) | `v1.3` Gold Recall | `flash-v1.3` Size (% of 38) | `flash-v1.3` Gold Recall |
|---|---:|---:|---:|---:|
| `p >= 0.05` | **7.70 (20.3%)** | **100.0%** | 10.47 (27.5%) | 98.0% |
| `p >= 0.10` | 5.83 (15.4%) | 94.1% | **7.70 (20.3%)** | **98.0%** |
| `p >= 0.20` | 4.07 (10.7%) | 90.2% | 5.67 (14.9%) | 96.1% |
| `top_8` | 8.00 (21.1%) | 92.2% | 8.00 (21.1%) | 96.1% |

## Decision Rule Verdict (#2675)

- **Standalone tagger: DO NOT ADOPT.** Both models match or beat the raw current tagger's
  precision at equal recall (`0.650` / `0.639` vs `0.365`), but fail the mandatory `>= 95%`
  evidence-span recovery gate (`8.6%` and `14.6%`).
- **Pre-filter variant: PROMISING (secondary).** At `p >= 0.05` (`v1.3`) or `p >= 0.10`
  (`flash-v1.3`), a single 0.3–0.8s decision pass narrows 38 taxonomy tags down to ~7.7 tags
  (~80% taxonomy prompt reduction) at 98–100% gold recall before the chat tagger produces final
  tags and timestamps. However, it still consumes ~7.2k input tokens/chapter and shares
  OpenRouter's 1,000 RPD pool with the anchor route.

## How to Reproduce

```bash
python3 evals/decision-tagger/freeze_inputs.py
/usr/local/bin/citypods-env python3 evals/decision-tagger/run_eval.py --op all --pace 3.2
python3 evals/decision-tagger/score_eval.py
```
