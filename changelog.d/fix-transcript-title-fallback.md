### Fixed

- **Transcript title jobs fall back while MiniMax is unavailable.** They named only MiniMax, so
  about 150 queued behind its one timing-out route. They now carry the same fallback models as
  agenda title jobs, and the queued ones are cancelled and asked again on the lane's next pass.
