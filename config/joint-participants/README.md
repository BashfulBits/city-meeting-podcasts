# Joint-meeting participant-membership ledgers (review/63, GH#2018)

One append-only `<source_key>.jsonl` per source. Rows are added by reviewed PR only; never edit or
delete a row (append a higher `seq` with `supersedes`). No ledger is read by search or feeds yet.
Schema and rules: `citypods/joint_participants.py`.
