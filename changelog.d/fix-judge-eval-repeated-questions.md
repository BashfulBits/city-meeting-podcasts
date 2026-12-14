- **Judge-eval cohort: a repeated question never reaches a judge twice.** Cohort rows frozen
  before #2995 repeat 11 questions, which made every sibling packet holding one fail the
  duplicate-answer-id check and exhaust its retry marker. Packets now drop repeats for every
  judge (not only Karpo), keep the original recipe for packets already answered, and `freeze`
  and `run` warn when the cohort holds repeated keys.
