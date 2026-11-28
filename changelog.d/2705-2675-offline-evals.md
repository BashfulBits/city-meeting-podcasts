### Added

- **Offline evaluation studies for #2675 and #2705.** Added standalone, cached evaluation harnesses,
  frozen inputs, raw results, and reports under `evals/decision-tagger/` (Perplexity Decider V1.3
  Free and Flash V1.3 Free on OpenRouter: match/beat raw tagger precision at equal recall, but
  fail the >=95% span-recovery gate at 8.6%/15.7% via `/api/alpha/extractions`, so standalone
  adoption is rejected; pre-filter shortlist retains 98–100% gold recall in ~7.7 tags) and
  `evals/embedding-search/` (Workers AI `@cf/google/embeddinggemma-2` vs `gemini-embedding-2` and
  lexical BM25 on 60 chapters / 24 queries: `embeddinggemma-2` scores `0.943`/`0.927` NDCG@10 at
  768/256 dims vs Gemini's `0.560`/`0.342` and BM25's `0.945`, with shard-size and 25k-meeting
  cost projections). No production routes, configs, or schemas changed.
