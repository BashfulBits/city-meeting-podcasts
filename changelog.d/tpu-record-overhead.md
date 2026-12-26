- **TPU transcription no longer rereads and rewrites the source record file for every recording.**
  The worker keeps it in memory and commits every 32 recordings instead of 5.
- **Source record files are written without indentation**, about a third smaller.
