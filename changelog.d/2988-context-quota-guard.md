- **Provider catalog context cap raises respect quota guards.** Context and re-measurement offers,
  and `/apply`, no longer raise Gemma AI Studio's `hard_input_ceiling` above its 14,400-token
  quota guard (compiled from the 16,000 TPM free-tier quota), even after a measured reduction.
  A single admitted request does not prove the aggregate quota allows a larger request, so the
  guard stays in place (fixes the `/apply` failure on #2988). Raises on other measured caps still
  apply.
