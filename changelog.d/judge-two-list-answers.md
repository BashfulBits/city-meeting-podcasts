### Fixed

- **Judge answers in two lists are kept.** An answer written into two reply lists is now read from
  the list its question asks for, instead of being dropped. Nemotron copied `grade` answers into
  `checks` to reach a list's minimum length (review/78 §9.2).
