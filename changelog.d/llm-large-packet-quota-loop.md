- **A large packet can no longer retry forever on one Gemini route.** A packet of 80% or more of a
  route's per-minute token quota now leaves that route after a token-quota refusal, while another
  route can still take it. One 236,000-token job had been sent to a 250,000 route 740 times.
