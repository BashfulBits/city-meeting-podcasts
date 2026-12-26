### Fixed

- **LLM dispatch: split a refused packet.** A packet refused for its content is now split, so one
  blocked judge question no longer fails a whole packet again and again. A Gemini Decision safety
  block is recorded as `content_policy_violation` rather than a request defect.
