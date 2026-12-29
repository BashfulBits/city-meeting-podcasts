### Fixed

- **LLM dispatch holds a provider's requests-per-minute limit across its models.** The Worker
  checked `rpm` per route only, so one BeatAPI account was asked for a second model inside the same
  minute and refused (about 170 refusals a day), each costing that account a call.
