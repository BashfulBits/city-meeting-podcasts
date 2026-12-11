### Fixed

- **LLM tags judged on the right passage.** The tag judge read only the rule tagger's `t`
  timestamp, so an LLM tag's evidence window was centred on its chapter's start instead of the
  quoted words (`start`), often leaving the quote out. Answers already stored are not re-asked
  (#2995).
