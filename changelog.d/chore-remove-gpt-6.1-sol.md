### Removed

- **GPT-6.1 Sol free routes.** `gpt-6.1-sol-free` returns 404 on both BeatAPI accounts, and the paid
  model will not be used. Both routes and the `remedy:p3` lane entry are removed. The retired
  `legacy-sol-v1` role plan stays so old stored observations still read; production runs
  `flash-deepseek-human-v3`, which never used Sol.
