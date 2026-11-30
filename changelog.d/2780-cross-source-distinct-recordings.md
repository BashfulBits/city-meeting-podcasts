- **Cross-source audit ignores distinct joint-meeting recordings (#2780).** A joint meeting
  posted once on each body's Swagit view lands one uid in two record stores with different media
  refs, so its audio spec hashes differ by construction and could never converge. The
  `cross-source-audio-divergence` check no longer reports or reconciles those copies; copies that
  share a recording are still compared and repaired as before.
