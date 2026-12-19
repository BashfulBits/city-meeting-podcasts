# Kaggle ASR kernel

`run.py` is the private Kaggle script kernel that transcribes a dispatched batch on GPU T4 x2
(review/73). It is a template: `citypods compute kaggle-dispatch` replaces the manifest placeholder
with the run manifest and a run-scoped ingest token, then `kaggle kernels push`es it.

- **Boot:** health-check the ingest Worker, assert two GPUs, shallow-clone this repository at the
  manifest's commit, verify `constraints/asr.txt`, `pip install` it, fetch the pinned model.
- **Run:** one process per GPU, one item per GPU at a time (longest first). Decode is the
  production recipe, `citypods.asr.transcribe(batch_size=8)`.
- **Send:** each result goes through a local spool to the `kaggle-ingest` Worker (words, then vtt,
  then the receipt). Anything unsent at exit is packed into one `/kaggle/working/spool.tar`.
- **Stop:** no new item starts within 30 minutes of the wall budget (or past the manifest's soft
  deadline); a stuck item is killed after a generous per-item ceiling and reported as `timeout`.

`probe.py` is the canary probe: it prints the GPU count, driver, CPU/RAM, CTranslate2 version and
supported GPU compute types (including `int8_float16`), and whether the ingest Worker answers.

Run the canary from Actions: **Kaggle canary** (`preflight` → `probe` → `small-run`). One-time setup:
a `kaggle-production` environment with `KAGGLE_API_TOKEN`, `KAGGLE_KERNEL_ID` (`owner/slug`),
`KAGGLE_INGEST_SECRET` (same value as the Worker's `INGEST_SECRET`) and `KAGGLE_INGEST_URL`.

`run.py` cannot be exercised end to end off Kaggle; `tests/test_kaggle_kernel.py` covers its pure
helpers (retry/spool/receipts/origin checks), and the canary covers the GPU path.
