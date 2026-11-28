### Fixed

- Swagit concat planning now measures each cached segment on the decoded clock instead of
  trusting the mp4 header, which can overstate a truncated segment (Austin Parks 2009-11-24:
  header 429.76 s, decoded 51.84 s). Short segments go through the GH#851 partial-source gate.
  No planner version bump: only repair-flagged episodes re-plan.
- A fresh audio-lane re-plan is no longer reverted by a non-audio lane's stale snapshot. Lanes
  that do not own audio already kept remote's audio. They now also keep remote's timeline,
  sources and chapters, so audio and the EDL it was rendered from stay together. Previously the
  moments lane left Dallas Landmark a1de3377 with new audio under its old timeline.
