### Added
- **Throwaway chaptered-MP3 test feed builder (GH#2859, review/62 §13.5):**
  `scripts/embedded_chapters_test_feed.py` renders a `[TEST]` feed of episodes that already have a
  chaptered MP3, with the production renderer and `embedded_chapters=True`, as a static site for
  podcast-app checks while serving is off. Reads only the selected sources' `episodes.json`.
