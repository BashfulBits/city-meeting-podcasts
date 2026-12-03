- Un-pause `beatapi_glm_5_3_flash_free` and `beatapi_secondary_glm_5_3_flash_free` and configure
  `reasoning_controls` (`low: {reasoning_effort: low}`) so `zai/glm-5.3-flash` lanes stay under
  BeatAPI's ~125 s edge cutoff (Refs #2859).
