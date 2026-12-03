### Fixed

- **A full lane queue now stops the producer asking.** `purpose_queue_full` joins the purpose-closed
  rejections in the dispatch client: after the first one, later jobs for that lane in the same
  process become deferred handles with no request. Before, `chapter-titles` kept sending one-job
  requests at a full 1,402-job queue (2026-12-02), each costing the Worker a count of the queue.
