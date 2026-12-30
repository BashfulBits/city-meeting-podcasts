- **Karpo shadow sample ended (review/59).** `judging.shadow_anchors` is now empty, so judge runs no
  longer queue packets for Karpo and Cloud Run starts it only for explicitly queued work. Waiting
  shadow packets, which held `judge:anchor` outstanding room, are dropped on later judge passes.
  Stored judgments are kept; nothing is re-run. review/59 records the spend and Backblaze B2 review.
