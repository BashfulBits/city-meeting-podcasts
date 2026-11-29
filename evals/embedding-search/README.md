# Embedding Search Evaluation (#2705)

Offline, evaluation-only study of semantic transcript search, pre-summarization passage retrieval,
cross-city topic clustering, shard-size impact, and cost/privacy trade-offs for
`@cf/google/embeddinggemma-2` (Cloudflare Workers AI) and `gemini-embedding-2` (Google Gemini API),
compared against a lexical BM25 baseline modeling CityPods' current client-side MiniSearch index
(`citypods/search.py`). No production code, search index, or config was modified.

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
  - `@cf/google/embeddinggemma-2`: `POST /client/v4/accounts/{acct}/ai/run/@cf/google/embeddinggemma-2`
    with OpenAI-style `{"input": [...]}` payloads (note: `{"text": [...]}` returns HTTP 400
    `AiError: Bad input`), evaluated at native `768` dims and Matryoshka-truncated `256` dims
    (L2-normalized).
  - `gemini-embedding-2`: `POST /v1beta/models/gemini-embedding-2:batchEmbedContents` with
    `taskType=RETRIEVAL_DOCUMENT` / `RETRIEVAL_QUERY` and `outputDimensionality` = `768` and `256`
    (L2-normalized).

## Known Limits & Failure Modes Observed

1. **Gemini free-tier TPM ceiling (`429 RESOURCE_EXHAUSTED`):** Unpaced batching of 30 chapters
   immediately hit Gemini's `30,000` input tokens/minute free-tier limit
   (`EmbedContentTokensPerMinutePerProjectPerModel-FreeTier`). Pacing to 6 chapters/batch with 32s
   sleep succeeded cleanly (`0.30–1.35s` per batch).
2. **Cloudflare Workers AI tail latency & schema:** Requires `Workers AI: Read` token permission
   and `{"input": [...]}` (not `{"text": [...]}`). Batch latencies (10 chapters/batch) ranged from
   `0.85s` to `34.14s` due to cold-start/queue spikes.
3. **Corpus size:** 60 chapters across 15+ sources is sufficient for directional retrieval, index
   sizing, and failure-mode measurement, not fine-grained ranking significance.

## Headline Results (`results/summary.json`)

| Model / Baseline | Dim | Overall NDCG@10 | Overall R@10 | Overall MRR | Exact NDCG@10 | Paraphrased NDCG@10 | Cross-City Topic Overlap@3 |
|---|---:|---:|---:|---:|---:|---:|---:|
| `bm25_lexical` | — | **0.9445** | **1.0000** | 0.9271 | **1.0000** | **0.9048** | — |
| `@cf/google/embeddinggemma-2` | 768 | 0.9433 | **1.0000** | **0.9313** | **1.0000** | 0.9028 | **0.4278** |
| `@cf/google/embeddinggemma-2` | 256 | 0.9269 | **1.0000** | 0.9122 | **1.0000** | 0.8747 | 0.4167 |
| `gemini-embedding-2` | 768 | 0.5597 | 0.9583 | 0.4425 | 0.7266 | 0.4404 | 0.3444 |
| `gemini-embedding-2` | 256 | 0.3419 | 0.7083 | 0.2596 | 0.5000 | 0.2290 | 0.3111 |

### Key Retrieval Findings

- **`@cf/google/embeddinggemma-2` matches BM25 and clearly outperforms `gemini-embedding-2`:**
  On ~10k-char (~2,000-token) municipal meeting chapters, Cloudflare's `embeddinggemma-2` achieved
  `100%` Recall@10 and `0.9433` NDCG@10 at 768 dims (`0.9313` MRR, slightly edging out BM25's
  `0.9271`), plus `0.4278` cross-city topic overlap@3. Even truncated to **256 dims**, it kept
  `98.3%` of its 768-dim NDCG@10 (`0.9269`, `100%` Recall@10).
- **`gemini-embedding-2` struggled on full-chapter text:** Despite `95.8%` Recall@10 at 768 dims,
  `gemini-embedding-2` ranked exact chapters much lower (`MRR = 0.4425`, `NDCG@10 = 0.5597`) and
  collapsed at 256 dims (`NDCG@10 = 0.3419`, paraphrased Recall@10 `50.0%`). Using it effectively
  would require sub-chapter passage chunking (~400 words/chunk), multiplying vector count by ~4–5×.

## Vector / Index Size vs. Client-Side Shard Limits (`citypods/search.py`)

CityPods' static search shards enforce `SHARD_SOFT_GZIP_BYTES = 1 MB` and
`SHARD_HARD_GZIP_BYTES = 2 MB` per source. Measured bytes per vector (`embeddinggemma-2`):

| Format | 768 dims (bytes/vec) | Max vecs in 1 MB soft / 2 MB hard | 256 dims (bytes/vec) | Max vecs in 1 MB soft / 2 MB hard |
|---|---:|---:|---:|---:|
| JSON floats (gzipped) | 7,143.1 B | 139 / 279 | 2,389.7 B | 418 / 836 |
| Raw `float32` (gzipped) | 2,859.1 B | 349 / 699 | 952.2 B | 1,050 / 2,100 |
| `int8` quantized (gzipped) | **445.4 B** | **2,244 / 4,489** | **165.8 B** | **6,030 / 12,061** |

**Implication:** A 500-meeting source at ~8 chapters/meeting (~4,000 vectors) in gzipped JSON at 768
dims would require **~28.6 MB** (14× over the 2 MB hard shard limit). With **256-dim `int8`
quantization** (`embeddinggemma-2` retains `0.927` NDCG@10), 4,000 chapter vectors take **~663 KB
gzipped** — fitting comfortably inside the 1 MB soft shard limit per source! Sub-chapter chunking
(4–5× more vectors) or full-archive search across 25k meetings would still point toward a serverless
vector index (e.g., Cloudflare Vectorize).

## Audio vs. Text Embedding Feasibility

CityPods already produces served-time ASR `.vtt` transcripts and word-level `.json` sidecars for
every transcribed meeting (`citypods/asr.py`). Embedding transcript text (~100 KB / ~25k tokens per
2-hour meeting) is compact, cacheable, and directly chunkable by chapter/speaker. Raw audio
embedding would require uploading ~50–150 MB of `.m4a` payloads per meeting, hitting inline payload
limits, incurring orders-of-magnitude higher bandwidth/compute cost, and blurring turn-level
semantics. Text embedding is strictly preferred.

## Cost, Quota, Privacy & Lock-In (85 Feeds / ~25k Historical Meetings)

Assuming ~25,000 historical meetings × ~25,000 transcript tokens/meeting = **~625M input tokens**
(and ~50 meetings/week ≈ 1.25M tokens/week ongoing):

- **Cloudflare Workers AI (`@cf/google/embeddinggemma-2`):**
  - **Pricing / Free tier:** `$0.0017 / 1M` input tokens (documented); 10,000 neurons/day free tier.
    Full 625M-token historical backfill is roughly **~$1.06** paid (or weeks/months on free tier).
  - **Privacy / Terms:** Cloudflare documents **zero data retention** for Workers AI inference.
- **Google Gemini API (`gemini-embedding-2`):**
  - **Free tier:** Measured **30,000 TPM** ceiling; 625M tokens at 30,000 TPM would take **~14.5 days**
    of continuous 24/7 pacing. Free-tier inputs may be logged/used by Google for product
    improvement.
  - **Paid Batch API:** Avoids free-tier logging and TPM bottlenecks (pricing per Gemini API docs).
- **Re-embedding Lock-In:** Vector spaces are incompatible across models (`embeddinggemma-2` vs
  `gemini-embedding-2`) and across dimension changes that cannot be derived from retained vectors.
  Any model switch requires re-embedding all 25k historical meetings and rebuilding the index;
  deriving 256-dim vectors from retained 768-dim Matryoshka vectors avoids re-embedding but still
  requires rebuilding the reduced index.

## How to Reproduce

```bash
python3 evals/embedding-search/freeze_corpus.py
/usr/local/bin/citypods-env python3 evals/embedding-search/run_eval.py
```
