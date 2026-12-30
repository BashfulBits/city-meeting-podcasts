- **A failure before the send no longer ends an LLM job at once.** An unreadable payload is retried
  up to ten times, a route with a missing key or setting stands down while the job waits, a request
  a route cannot take uses only that route's turn, and only a missing payload fails immediately.
