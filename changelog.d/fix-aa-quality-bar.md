- **Artificial Analysis contract no longer depends on two named models.** AA still lists
  GPT-OSS-120B and Nemotron-3 Super but publishes no Intelligence Index for them, which failed the
  weekly endpoint contract. The pinned fallback pair is removed; the contract now checks the bar
  production computes from the models our lanes run. The quality fetch also stops calling AA's
  retired `/api/v2/data/llms/models` path (HTTP 410). The issue
  now also follows AA's index version: scores from different versions are never compared, and a
  withdrawn lane score no longer moves the bar. No stored artifacts are invalidated.
