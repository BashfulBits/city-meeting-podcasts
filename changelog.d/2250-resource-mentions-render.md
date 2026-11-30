- **Review/64 PR 5: render AI-extracted resource links, default off (GH#2250).** New
  `feeds.episode_resource_mentions_html` plus a permalink block show verified statute links under
  their own "Referenced in this meeting (AI-extracted; links checked automatically)" heading,
  never in `ep.links` or the official links. Rows are re-checked at render (https, ok/recheck
  only, at most 8, canonical resolver labels). Feed and page hashes include the rows only while
  `resource_links.enabled` is true, so output is byte-identical when the flag is off or empty.
