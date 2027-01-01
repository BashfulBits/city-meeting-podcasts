- **NVIDIA GLM 5.3 Flash streaming (`nvidia_z_ai_glm_5_3_flash`).** Enable `stream_response: true`
  after confirming a ~302 s non-streaming HTTP 504 cutoff (96/96 200s < 300 s and 25/25 504s at
  302.1–302.9 s since 2026-12-28; direct 16k non-streaming probe 504 at 302.35 s). Streamed proof
  through AI Gateway ran 364.48 s (16k, 1.92 MB) and 456.53 s (32k, 2.80 MB), plus a 5-item
  `json_schema` `stop` reply (20.15 s, `schema_ok: True`), all parsed identically by
  `parseChatStreamTail` and `assemble_chat_stream`. Output cap remains 4096.
