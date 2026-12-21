- **Gold-set A/B on the Kaggle T4s (review/73 §4.5).** `scripts/kaggle_gold_ab.py` and
  `workers/kaggle-asr/gold_ab.py` decode the 109 human gold clips and two one-hour recordings under
  each compute type, batch size and token cap, and score them with the maintainer's `score.py`;
  only audio goes to a private Kaggle dataset, never the transcripts. `transcribe()` gains
  `max_new_tokens` (unset changes nothing). Result: `int8_float16` is identical to `int8` in output
  and speed, `float16` is no faster and slightly worse, batch 16 is 2.4% faster than 8 with the
  same WER, and a 256-token cap loses words. No production change.
