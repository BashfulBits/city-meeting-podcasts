### Fixed

- **Worker `model_routing` overflow expansion.** Implemented `model_routing` expansion in
  `modelsForJob` (`workers/llm-dispatch-v2/src/routes.js`) and included `model_routing` (with
  `index_version: 3`) in `_catalogDigest` so queued `deepseek/deepseek-v4-flash` jobs are
  re-indexed and dispatched to `deepseek/deepseek-v4.1-flash` overflow routes.
