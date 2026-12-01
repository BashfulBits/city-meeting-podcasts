### Removed

- **Weekly H16 availability-digest workflow.** Removed `.github/workflows/availability-digest.yml`
  and its workflow tests in `tests/test_workflows.py`; empty recordings continue to be
  automatically promoted from `suspected_empty` to `confirmed_empty` by `citypods.availability`.
