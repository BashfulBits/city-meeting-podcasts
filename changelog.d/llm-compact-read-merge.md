- **The dispatch Worker stops over-reading its queue.** Finding a model's next jobs read a full
  page from every group naming it. It now reads about one page. The queue breakdown in
  `/v2/stats` is rebuilt every ten minutes, not on every call, and each call logs its rows read.
