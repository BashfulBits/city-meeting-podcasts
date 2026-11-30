- **Review/64 PR 1: Tier 0 resource-link building blocks (GH#2250).** New `citypods/resource_links.py`
  with the URL-free `ResourceMention` contract, verbatim quote grounding, regex window finder,
  closed resolver table (Texas statute, config-only municipal code, agenda-packet and numbered
  instrument), Open Meetings §551.071–.089 denylist and commenter-privacy screens. Pure functions,
  unused by any stage; `resource_links.enabled` is a new default-off config flag. No pipeline,
  recipe-hash or feed change.
