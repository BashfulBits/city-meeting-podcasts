- **Fix chapter-title dotted markers and mechanical grounding false positives** (`GH#2859`):
  - Extend `_STRIP_MARKER` and `locate_expected()` to strip multi-segment dotted outline prefixes
    (`6.1.`, `4.8.`, `3.a.`) without truncating decimals (`10.5`), handle single-line prefixed
    agenda items, and preserve ambiguity between adjacent numbered items.
  - Strip short possessives (`'s` / `’s`) before `_norm()` in `_words()`, and allow two-digit
    year-span end years (`2024-25`, bound to that token span), ordinal quarter phrases (`Q1`-`Q4`),
    and `TxDOT` expansion (`Texas Department of Transportation`) during grounding checks.
