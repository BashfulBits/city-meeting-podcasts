- **Fix audio failures that no retry could clear.** (#2781) Recordings with about 100 or more cuts
  failed every encode, multi-part Swagit meetings stopped being planned once their timeline stage
  was marked complete, and recordings whose publisher stores an HTML "404" page as the file were
  retried forever. ffmpeg failures are now stored as `ffmpeg-error` and log their stderr. Every
  stored audio failure is retried once (`AUDIO_HANDLING_REVISION` 3).
