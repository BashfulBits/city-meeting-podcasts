- **Player streams are always fetched through the relay.** A runner the stream host answered read
  the stream directly, which lost segments, took up to 80 minutes per recording and blocked relayed
  downloads. The direct read now happens only where no relay is configured.
