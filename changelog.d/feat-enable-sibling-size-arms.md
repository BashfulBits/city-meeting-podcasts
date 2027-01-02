- **Enabled Phase 4 controlled packet-size arms on `judge:sibling` (`review/78` §11, #3769).**
  Sets `judging.sibling_size_arms.enabled: true` (`small: 0.72`, `base: 1.0`, `large: 1.4`) after
  passing the 2027-01-02 Phase 1 one-week check (`review/78` §8.4), the judge re-measure (§9), and
  valid-item reporting (`judge:sibling`: 22,898 valid items, 99% valid share, 100% completion on
  2027-01-01). No pipeline-version change and no backfill; `CITYPODS_ADAPTIVE_PACKING=0` disables
  it.
