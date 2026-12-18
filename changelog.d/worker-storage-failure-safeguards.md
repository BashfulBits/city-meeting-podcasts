- **Workers stop on storage failures instead of failing episodes.** Modal, Beam and Cloud Batch
  workers check they can write before claiming, return an episode to the queue when storage fails,
  and stop after three such failures in a row. Cloud Batch tasks exit 2 when that happens.
