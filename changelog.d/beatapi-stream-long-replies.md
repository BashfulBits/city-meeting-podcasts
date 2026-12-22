### Changed

- **BeatAPI DeepSeek and GLM replies are streamed (`review/75`).** The four free chat routes on both
  accounts set `stream_response: true`, `output_context_limit: 65536` and
  `response_timeout_seconds: 780`, so a long reply is no longer cut off at BeatAPI's ~125 s
  non-streaming limit. HY4 and other BeatAPI routes are unchanged. To revert a route, set
  `stream_response: false` and recompile.
