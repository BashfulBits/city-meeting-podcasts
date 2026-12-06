### Fixed

- **Chapter-title fallback: item labels and cut titles (GH#2859, review/62 §14.28).** A capital
  "A" ending a title ("Item A", "Item IV-A") is an item label, not a cut-off article, so the
  `clipped` check no longer rejects it. Title-casing keeps item labels as written, where the
  fallback had served "Item a" for 600 chapters. A fallback over 45 characters drops its leading
  agenda markers ("2.", "6. B.") and is cut between words, never after "of" or "and".
