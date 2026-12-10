### Changed

- **Queued LLM jobs carry real token counts per model.** Producers count each job with the
  tokenizer of every model it may run on (`config/tokenizers.yml`) and the Worker uses those counts
  instead of a learned chars/4 ratio; the chapter tagger packs against each route's `token_limit`.
  Over 1,015 stored calls no provider reported more tokens than counted, where chars/4 was off by
  up to 3.1x. Without a count, behaviour is unchanged; `CITYPODS_TOKEN_COUNT=0` turns it off.
- **Typed-question (decision) models are counted too:** Gemini Decision 1, Perplexity Decider and
  both Karpo models, whose real input is far above chars/4 (Karpo reads each question twice). The
  judge packers size packets by those counts. Over 4,347 Karpo eval requests the count was never
  more than 6 tokens off.
