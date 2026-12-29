- **Provider catalog can raise a configured route's input window.** When a probe was served more
  input than `input_context_limit` holds (`beatapi_hy4_1_flash_free`: 726k against a 128,000
  default), re-measurement now offers one checkbox that raises the window and sets
  `hard_input_ceiling` to the served size. It used to clip the measurement to window minus output
  and offer that (62,464) as a "raise", which would have cut input room. No ceiling is offered at
  or above window minus output, and an output reduction is no longer clipped to a few hundred
  tokens on routes whose input and output caps already overlap the window.
