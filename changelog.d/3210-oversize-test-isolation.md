- **Tests no longer file production "LLM request too large" issues (#3210).** The remedy workflow
  runs the full pytest suite on a runner whose `RUNNER_TEMP` holds the real oversize report, so a
  test that tripped an oversize path (fixture source `test-source`) filed a warning issue. An
  autouse fixture now points `CITYPODS_OVERSIZE_REPORT` at a per-test temp file.
