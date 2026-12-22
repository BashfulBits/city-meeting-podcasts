- **Judge sibling.** Perplexity Decider V1.3 joins Qwen3.8-27B as a sibling for Nemotron-produced
  entries, because Qwen's Groq quota (about 200k tokens a day) left its queue full. Decision
  models can now sit in the sibling lane, their probability stored as a yes/no vote (review/58).
