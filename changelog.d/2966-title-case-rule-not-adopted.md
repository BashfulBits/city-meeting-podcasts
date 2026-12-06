### Removed

- **Title Case grounding rule not adopted (GH#2966, review/62 §14.27).** The shadow rule would
  have rescued 198 chapters (0.16% of LLM-titled chapters, against a 1% bar), so it, its shadow
  record and the rolling monitor issue job in `chapter-titles.yml` are removed.

### Changed

- **Rejected chapter-title answers are kept for every reason.** `failures[cid][i].answer` stores
  the rejected titles, the words the grounding check held against them, whether the chapter had
  agenda text, and a 300-character excerpt, so provider-title fallbacks can be studied. Never
  served.
