# Embedding Search Evaluation (#2705)

Offline, evaluation-only study of semantic transcript search, cross-city topic clustering,
shard-size impact, and neuron/cost/privacy trade-offs across **all 6 English/multilingual
Cloudflare Workers AI embedding models** (`@cf/google/embeddinggemma-2`, `@cf/baai/bge-m3`,
`@cf/qwen/qwen3-embedding-0.6b`, `@cf/baai/bge-small-en-v1.5`, `@cf/baai/bge-base-en-v1.5`,
`@cf/baai/bge-large-en-v1.5`) and Google's `gemini-embedding-2`, compared against a lexical BM25
baseline modeling CityPods' current client-side MiniSearch index (`citypods/search.py`).
No production code, search index, or config was modified.

## Provenance & Selection Method

- **Corpus (`corpus.json`):** All 60 real municipal meeting chapters from
  [`evals/open-weight-decision/manifest.json`](../open-weight-decision/manifest.json), spanning 15+
  source feeds across North Texas and Austin (527–10,988 chars/chapter, median 9,917 chars), paired
  with `gold_tags` (`gold.json`) and `suggested_tags` (`production_reference.json`) for cross-city
  clustering evaluation.
- **Queries (`queries.json`):** 24 human-verified queries grounded in the 60 chapters: 10 exact/lexical
  queries (specific case numbers, street/park names, project titles) and 14 colloquial/paraphrased
  queries (e.g., "backyard cottages, granny flats, and parking rules for housing").
- **Models & settings (`run_eval.py`):**
  - `bm25_lexical`: Pure-Python BM25 (`k1=1.5, b=0.75`) over `title + text`.
  - Cloudflare Workers AI (`/client/v4/accounts/{acct}/ai/run/<model>`):
    - `@cf/google/embeddinggemma-2` (`{"input": [...]}` payload; native `768d` + Matryoshka `256d`).
    - `@cf/baai/bge-m3`, `@cf/qwen/qwen3-embedding-0.6b`, `@cf/baai/bge-small-en-v1.5`,
      `@cf/baai/bge-base-en-v1.5`, `@cf/baai/bge-large-en-v1.5` (`{"text": [...]}` payload).
    - (`@cf/pfnet/plamo-embedding-1b` was excluded as a Japanese-specialized model.)
  - `gemini-embedding-2`: `POST /v1beta/models/gemini-embedding-2:batchEmbedContents` with
    `taskType=RETRIEVAL_DOCUMENT` / `RETRIEVAL_QUERY` and `outputDimensionality` = `768` and `256`.

## Known Limits & Failure Modes Observed

1. **Cloudflare `@cf/qwen/qwen3-embedding-0.6b` batch size limit (`400 code 3030`):**
   Returned `AiError: input too big` at `batch_size=10` (~100k chars/batch) despite succeeding
   on individual 10,988-char chapters; re-running at `batch_size=2` succeeded cleanly.
2. **BGE v1.5 512-token truncation:** `@cf/baai/bge-{small,base,large}-en-v1.5` have 512-token
   context windows and silently truncate longer chapters, hurting recall and ranking while costing
   12×–120× more neurons than `embeddinggemma-2`.
3. **Gemini free-tier TPM ceiling (`429 RESOURCE_EXHAUSTED`):** Unpaced batching hit Gemini's
   `30,000` input tokens/minute free-tier limit; pacing to 6 chapters/batch with 32s sleep succeeded.
4. **Corpus size:** 60 chapters across 15+ sources is sufficient for directional retrieval, index
   sizing, and failure-mode measurement, not fine-grained ranking significance.

## Headline Results (`results/summary.json`)

| Model / Baseline | Dim | Overall NDCG@10 | R@10 | MRR | Paraphrased NDCG@10 | Cross-City Overlap@3 | `int8` Gzip B/vec (1M / 2M shard) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `bm25_lexical` | — | 0.9445 | **1.0000** | 0.9271 | 0.9048 | — | — |
| `@cf/baai/bge-m3` | 1024 | **0.9685** | 0.9792 | **0.9792** | **0.9460** | 0.3556 | 591.2 B (1,691 / 3,383) |
| `@cf/google/embeddinggemma-2` | 768 | 0.9433 | **1.0000** | 0.9313 | 0.9028 | **0.4278** | 445.4 B (2,244 / 4,489) |
| `@cf/google/embeddinggemma-2` | 256 | 0.9269 | **1.0000** | 0.9122 | 0.8747 | 0.4167 | **165.8 B (6,030 / 12,061)** |
| `@cf/baai/bge-large-en-v1.5` | 1024 | 0.9294 | 0.9583 | 0.9276 | 0.8790 | 0.3278 | 592.2 B (1,688 / 3,376) |
| `@cf/baai/bge-base-en-v1.5` | 768 | 0.9167 | 0.9583 | 0.9047 | 0.8571 | 0.3333 | 462.8 B (2,160 / 4,321) |
| `@cf/baai/bge-small-en-v1.5` | 384 | 0.8859 | 0.9167 | 0.8917 | 0.8044 | 0.3222 | 248.1 B (4,030 / 8,061) |
| `@cf/qwen/qwen3-embedding-0.6b` | 1024 | 0.8915 | 0.9583 | 0.8782 | 0.8139 | 0.4056 | 597.8 B (1,672 / 3,345) |
| `@cf/qwen/qwen3-embedding-0.6b` | 256 | 0.9188 | 0.9583 | 0.9111 | 0.8608 | 0.4000 | 171.3 B (5,838 / 11,677) |
| `gemini-embedding-2` | 768 | 0.5597 | 0.9583 | 0.4425 | 0.4404 | 0.3444 | 444.1 B (2,251 / 4,503) |
| `gemini-embedding-2` | 256 | 0.3419 | 0.7083 | 0.2596 | 0.2290 | 0.3111 | 166.8 B (5,995 / 11,990) |

## Neuron Cost & 25k-Meeting Backfill Projection (625M Tokens)

Assuming ~25,000 historical meetings × ~25,000 transcript tokens/meeting = **~625M input tokens**
and Cloudflare's **$0.011 / 1,000 neurons** rate (**10,000 free neurons/day** = **$0.11/day**):

| Model | Documented $/1M Tokens | Neurons / 1M Tokens | 625M Backfill Cost | Free-Tier Days (10k/day) |
|---|---:|---:|---:|---:|
| **`@cf/google/embeddinggemma-2`** | **$0.0017** | **~155** | **~$1.06** | **~9.7 days** |
| `@cf/baai/bge-m3` | $0.0120 | ~1,091 | ~$7.50 | ~68 days |
| `@cf/qwen/qwen3-embedding-0.6b` | $0.0120 | ~1,091 | ~$7.50 | ~68 days |
| `@cf/baai/bge-small-en-v1.5` | $0.0200 | ~1,818 | ~$12.50 | ~114 days |
| `@cf/baai/bge-base-en-v1.5` | $0.0666 | ~6,058 | ~$41.63 | ~379 days |
| `@cf/baai/bge-large-en-v1.5` | $0.2040 | ~18,582 | ~$127.50 | ~1,161 days |

## Recommendation

- **Primary choice (best neuron efficiency + shard fit + cross-city clustering):
  `@cf/google/embeddinggemma-2` at 256d `int8` (or 768d if server-side).** Uses **7×–120× fewer
  neurons** than every other Cloudflare embedding model (~10 days free tier or ~$1.06 paid for the
  full 25k-meeting catalog), achieves `100%` Recall@10 (`0.943` NDCG@10 at 768d, `0.927` at 256d),
  leads all models in cross-city topic overlap (`0.428`), and fits **~6,030 vectors per 1 MB soft
  shard** at 256d `int8` gzipped.
- **Quality-first alternative: `@cf/baai/bge-m3` (1024d).** Highest overall ranking (`0.969`
  NDCG@10, `0.979` MRR, `0.946` paraphrased NDCG@10), at 7× the neuron cost (~$7.50 / ~68 days
  free tier) and 3.6× larger vectors (`591 B/vec` `int8` gzipped).
- **Do not use:** `bge-{small,base,large}-en-v1.5` (512-token truncation, worse accuracy, 12×–120×
  higher cost), `qwen3-embedding-0.6b` (`0.8915`/`0.9188` NDCG@10, 7× higher neuron cost, requires
  `batch_size<=2` on chapters), or `gemini-embedding-2` (weak full-chapter ranking, 30k TPM
  ceiling, free-tier logging).

## Audio vs. Text, Privacy & Re-Embedding Lock-In

- **Text over audio:** Embedding existing served-time `.vtt` transcripts (~100 KB / ~25k tokens) is
  orders of magnitude cheaper and cleaner than uploading 50–150 MB `.m4a` audio payloads.
- **Privacy:** Cloudflare documents **zero data retention** for Workers AI inference; Gemini free
  tier inputs may be logged/used for product improvement.
- **Re-embedding lock-in:** Vector spaces are incompatible across models and across dimension changes
  that cannot be derived from retained vectors. Any model switch requires re-embedding all 25k
  historical meetings and rebuilding the index; deriving 256-dim vectors from retained 768-dim
  Matryoshka vectors avoids re-embedding but still requires rebuilding the reduced index.

## How to Reproduce

```bash
python3 evals/embedding-search/freeze_corpus.py
/usr/local/bin/citypods-env python3 evals/embedding-search/run_eval.py
```
