- Fix CF Worker `output_budget_exhausted` retries to record the cut-off route in
  `size_excluded_routes` so sibling larger-output routes are tried instead of repeating the same
  too-small route (Refs #2859).
