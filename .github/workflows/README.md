# Workflows

The display name's prefix groups the Actions sidebar. File names are stable: scripts, docs and
`gh run list --workflow` refer to them, so rename the display name, not the file.

| Prefix or name | What it covers |
| --- | --- |
| `ASR:` | transcription, transcript audits and quality, diarization, GPU dispatch |
| `LLM:` | model lanes (tags, moments, judge, chapters) and their reports and probes |
| `Deploy:` | the site and the Cloudflare and Modal workers |
| `Maintenance:` | manual repairs and resets, storage reclaim, control-plane check |
| `Feeds:` | feed health, new feeds and city discovery, and unexpected-body remedies |
| `Dependencies:` | lock files, vendored pins, blocked upgrades and the ffmpeg build |
| `CI`, `CodeQL`, `PR Preview`, smoke and compatibility | checks on a pull request |
| everything else | the content pipeline (audio, search, feeds) and repository automation |

## Red or warning

A failed run is filed in the **Workflow health** issue, so fail only when a person has to act:

- **Fail:** the run did none of its work, data could be wrong or lost, or a retry would hit the
  same error.
- **Warn** (`::warning::`): some items were deferred or errored and a later run retries them.

## Manual repairs

A one-off repair for a fixed set of records is removed once it has been applied; git history keeps
it. A repair that will be needed again stays, with a dry-run default.
