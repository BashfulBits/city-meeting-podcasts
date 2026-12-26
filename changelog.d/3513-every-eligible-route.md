- **A job fails only when no eligible route is left (review/78 phase 1, #3513).** Size refusals,
  cut-off or invalid replies, request defects, two timeouts or three server errors use up one
  route's turn; capacity, rate limits and other provider waits never do. Learned input ceilings no
  longer fail a job that has not tried a route. Jobs that could fit in smaller packets fail as
  `split_required`.
