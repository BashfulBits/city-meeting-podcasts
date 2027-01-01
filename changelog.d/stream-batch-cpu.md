- **Smaller stream relay batches.** The relay asks for 15 segments per Worker request instead of
  30, because calls of 30 ran over the free plan's 10 ms CPU limit and were cut off.
