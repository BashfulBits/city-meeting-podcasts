# Over-cap split run: hand score

Verdicts: `verdicts.json`, 49 keys.


## City Council Meetings – Jun 28, 2018 (`1d3412d84968b853`)

14.3 h, 42 agenda items, 40 published chapters.

- **split**: 11/11 scored, 8 true, 3 false, 0 unsure, 0 unscored. Correct 72.7%, wrong 27.3%.
  False anchors: 2 within 60 s of a published chapter start (right time, wrong or unpublished item), 1 far from every chapter (wrong time).
- **single**: 27/27 scored, 26 true, 1 false, 0 unsure, 0 unscored. Correct 96.3%, wrong 3.7%.
  False anchors: 1 within 60 s of a published chapter start (right time, wrong or unpublished item), 0 far from every chapter (wrong time).

Agenda rows both arms anchor (10): 1, 2, 11, 12, 22, 27, 28, 33, 39, 41.
Same verdict on 7 of them (7 true).

Only the split anchors rows: 40.
Only the single call anchors rows: 10, 17, 18, 19, 20, 21, 23, 24, 25, 26, 31, 34, 35, 36, 37, 38, 42.

Coverage: 27 items carry a hand-true anchor. An arm covers one when it anchors within 60 s of that time.
- split: 10 of 27 (37.0%)
- single: 26 of 27 (96.3%)
- agenda row 27 (Conduct public hearing and approve Smoot/Terrace Park Historic Distric) is marked true at two times more than 120 s apart (split 02:02:49, single 01:59:38); only one can be the start

## City Council Meetings – Oct 18, 2012 (`56450832da0ac0fe`)

11.7 h, 14 agenda items, 47 published chapters.

- **split**: 11/11 scored, 11 true, 0 false, 0 unsure, 0 unscored. Correct 100.0%, wrong 0.0%.

Coverage: 11 items carry a hand-true anchor. An arm covers one when it anchors within 60 s of that time.
- split: 11 of 11 (100.0%)

## Totals

| arm | anchors | scored | true | false | unsure | correct | wrong |
|---|---|---|---|---|---|---|---|
| split | 22 | 22 | 19 | 3 | 0 | 86.4% | 13.6% |
| single | 27 | 27 | 26 | 1 | 0 | 96.3% | 3.7% |

The shares above are precision over the anchors an arm emitted. The coverage lines count the other way: of the items a reviewer confirmed, how many the arm anchors at all.
