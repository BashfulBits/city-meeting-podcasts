# Locator split evaluation (review/65 section 8)

Scored offline from frozen results. Criterion 5 (human spot check on real over-cap packets) is not computed here.

- U: valid 11/12, recall 65.1% (71/109), seam n/a% of 0, false-anchor 1.1%, wrong-anchor 23.7%
- S2: valid 11/12, recall 74.3% (81/109), seam n/a% of 0, false-anchor 11.9%, wrong-anchor 22.9%
  - vs U: 9.2 pts (95% -21.7 to 38.9); pass bar {'1_validity_all': False, '2_non_inferior': False, '3_seam': None, '4_false_anchor': True}
- S3: valid 10/12, recall 64.2% (70/109), seam 33.3% of 3, false-anchor 15.9%, wrong-anchor 18.6%
  - vs U: -0.9 pts (95% -39.3 to 35.5); pass bar {'1_validity_all': False, '2_non_inferior': False, '3_seam': False, '4_false_anchor': True}
