### Fixed

- **LLM dispatch sends one provider request per dispatch by default.** AI Gateway's default made up to three
  attempts for most providers, so a refused call could spend three of a route's daily requests while
  the Worker counted one. Retries stay with the Worker, which charges them to the route's quota.
