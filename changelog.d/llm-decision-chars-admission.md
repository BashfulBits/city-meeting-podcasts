- **Gemini Decision requests are sized the way Google counts them.** Google admits them on
  characters divided by four, not on real tokens, so the Worker and the judge packer now size them
  that way. Requests near the minute limit are no longer sent only to be refused.
