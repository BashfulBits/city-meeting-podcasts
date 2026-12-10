### Added
- **General Picture-in-Picture (PiP) slide detection** (`citypods/slides.py`, `citypods/stages.py`):
  Pass 1 now detects both full-frame static slides and split-screen/PiP slides in a single
  streamed pass by tracking block-level motion over a 32x18 grid (`160x90` grayscale keyframes)
  and cropping any persistent 16:9 slide region (>= 60% of frame width and height) when motion
  stays outside it. Bumps `SLIDES_PIPELINE_VERSION` to `"2"` (`SLIDES_RECIPE`
  `"2:jpeg-1280x720-pad-q82-v1"`), so already-stored `ep.slides` records are auto-invalidated
  and gradually re-processed within the per-run caps (`max_episodes_per_run`,
  `max_video_gb_per_run`).
