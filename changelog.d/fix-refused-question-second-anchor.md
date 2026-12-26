### Fixed

- **A judge question Gemini refuses now goes to the second anchor.** When a one-question packet
  is still content-blocked, the judge ledger records the refusal and the subject takes the next
  anchor independent of its producer, instead of retrying Gemini until the retry limit.
