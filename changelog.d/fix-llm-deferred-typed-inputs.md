- **Deferred judge packets keep their request shape.** A `judge:anchor` packet deferred by the
  daily ingress cap or a 429 was resubmitted as a chat prompt, which the decision route cannot
  send, so it failed after two tries. The deferred record now stores `systemone`, `karpo` and
  `schema_min_items`, older records are recovered from their stored question set, and the Worker
  logs why a request could not be built (`dispatch_prepare_failed`).
