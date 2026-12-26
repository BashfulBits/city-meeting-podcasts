- **A run no longer treats a record file it could not download as empty.** One storage read error
  let an Audio run rebuild a source from the provider listing and write that over its records,
  erasing 515 "removed by the publisher" verdicts. The run now fails instead.
