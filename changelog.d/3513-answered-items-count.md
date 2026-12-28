### Fixed
- **Answered judge items are counted correctly.** The LLM outcome record's `answered_items` counts
  only the items that were asked, not every id in the reply (#3513).
