### Added

- **Expanded Cloudflare Workers AI embedding comparison (#2705).** Evaluated `@cf/baai/bge-m3`,
  `@cf/qwen/qwen3-embedding-0.6b`, and `@cf/baai/bge-{small,base,large}-en-v1.5` alongside
  `@cf/google/embeddinggemma-2` and `gemini-embedding-2` in `evals/embedding-search/`, and
  recorded the model selection recommendation in `review/13-per-meeting-pages-and-search.md` and
  `review/11-technical-design-roadmap.md` (`@cf/google/embeddinggemma-2` primary for 7×–120× fewer
  neurons and 256d `int8` shard fit; `@cf/baai/bge-m3` quality-first runner-up).
