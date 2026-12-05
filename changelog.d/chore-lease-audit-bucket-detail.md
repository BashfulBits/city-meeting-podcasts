- **Work-lease census detail mode.** The manual `audit_work_leases.py` audit can restrict detail
  rows to bucket-key fragments (`--only`) and now reports, per retained row, whether the source is
  still configured, whether a record exists, whether the record's own transcript/words keys
  resolve to objects, and every transcript object stored under the uid. Those facts distinguish a
  record claiming a missing object from a census classifier that cannot see a provider-native
  layout or a source the config no longer produces.
